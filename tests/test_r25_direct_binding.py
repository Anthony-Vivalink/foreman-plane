"""Interleave real writes at the R24 review's attribution and commit boundaries."""
import hashlib
import json
import os
import shlex
import sys
import threading
from pathlib import Path
from unittest.mock import patch

import test_r24_authorized_direct_write as single
import test_r25_authorized_direct_directories as tree
import test_r26_classification_priority as aux
from foreman_plane import runner
from foreman_plane.isolation import Isolation
from foreman_plane.runner import Dispatcher, RunResult


GOOD = b"GOOD\n"
SHA = hashlib.sha256(GOOD).hexdigest()


def before_publish(action):
    original = Isolation.publish

    def interleave(iso, *args, **kwargs):
        action()
        return original(iso, *args, **kwargs)

    return patch.object(Isolation, "publish", interleave)


def replace_same(path):
    old = path.stat()
    temp = path.with_name("replacement")
    temp.write_bytes(path.read_bytes())
    os.utime(temp, ns=(old.st_atime_ns, old.st_mtime_ns))
    os.replace(temp, path)
    assert path.stat().st_ino != old.st_ino
    return path.stat().st_ino


class DirectBindingTests(single._Case):
    def assert_red(self, dispatcher, receipt):
        self.assertNotEqual(receipt["verdict"], "pass")
        self.assertFalse(self.ledger.is_dependency_satisfied(single.TASK))
        self.assertFalse(dispatcher._authority_path(single.TASK).exists())
        self.assertFalse(any(e.get("verdict") == "pass" for e in self.events("done")))

    def test_good_to_bad_at_publish(self):
        with before_publish(lambda: self.final.write_bytes(b"BAD\n")):
            d, r = self.dispatch(single._Body(self.final))
        self.assertEqual(r["acceptance_sha256"], SHA)
        self.assertEqual(r["publish_errors"][0]["error"], "direct_version_changed")
        self.assert_red(d, r)
        self.assertFalse(self.events("accepted_version"))
        self.assertEqual(self.final.read_bytes(), b"BAD\n")

    def test_missing_initially_then_disappears_before_publish(self):
        self.final.unlink()
        with before_publish(self.final.unlink):
            d, r = self.dispatch(single._Body(self.final))
        self.assertEqual(r["acceptance_sha256"], SHA)
        self.assert_red(d, r)
        self.assertFalse(self.final.exists())

    def test_missing_initially_then_disappears_before_locked_detection(self):
        self.final.unlink()
        original = Isolation.freeze

        def vanish(iso, *args, **kwargs):
            result = original(iso, *args, **kwargs)
            self.final.unlink()
            return result

        with patch.object(Isolation, "freeze", vanish):
            d, r = self.dispatch(single._Body(self.final))
        self.assertEqual(r["commit_reason"], "accepted_bytes_changed")
        self.assert_red(d, r)
        self.assertFalse(self.final.exists())

    def test_candidate_cannot_be_replaced_with_other_green_bytes(self):
        original = runner.verify

        def swap(*args, **kwargs):
            self.final.write_bytes(b"GOOD2\n")
            return original(*args, **kwargs)

        with patch.object(runner, "verify", swap):
            d, r = self.dispatch(single._Body(self.final))
        self.assert_red(d, r)
        self.assertEqual(r["acceptance_reason"], "direct_bytes_changed")
        self.assertFalse(self.events("direct_write_authorized"))
        self.assertEqual(self.final.read_bytes(), b"GOOD2\n")

    def _external(self, exit_code):
        original = Dispatcher._direct_final_candidates

        def external(*args, **kwargs):
            self.final.write_bytes(GOOD)
            return original(*args, **kwargs)

        class NoOutput:
            def run(inner, task, **kwargs):
                return RunResult(exit_code)

        with patch.object(Dispatcher, "_direct_final_candidates", staticmethod(external)):
            d, r = self.dispatch(NoOutput())
        self.assert_red(d, r)
        self.assertFalse(self.events("direct_write_authorized"))
        self.assertEqual(r["change_classification"][0]["evidence"]["author"], "unknown")
        self.assertEqual(r["rolled_back"], [])
        self.assertEqual(self.final.read_bytes(), GOOD)

    def test_external_after_no_output_exit_zero(self):
        self._external(0)

    def test_external_after_no_output_exit_one(self):
        self._external(1)

    def test_external_thread_inside_window_is_not_the_body(self):
        class Concurrent:
            def run(inner, task, **kwargs):
                other = threading.Thread(target=self.final.write_bytes, args=(GOOD,))
                other.start()
                other.join()
                return RunResult(0)

        d, r = self.dispatch(Concurrent())
        self.assert_red(d, r)
        self.assertFalse(self.events("direct_write_authorized"))
        self.assertEqual(self.final.read_bytes(), GOOD)

    def test_an_empty_append_is_not_authorship(self):
        class EmptyAppend:
            def run(inner, task, **kwargs):
                other = threading.Thread(target=self.final.write_bytes, args=(GOOD,))
                other.start()
                other.join()
                with self.final.open("ab") as stream:
                    stream.write(b"")
                return RunResult(1)

        d, r = self.dispatch(EmptyAppend())
        self.assert_red(d, r)
        self.assertEqual(r["change_classification"][0]["evidence"]["author"], "unknown")
        self.assertEqual(self.final.read_bytes(), GOOD)

    def test_same_bytes_new_owner_at_observation(self):
        original = Dispatcher._observe_targets

        def swap(*args, **kwargs):
            replace_same(self.final)
            return original(*args, **kwargs)

        with patch.object(Dispatcher, "_observe_targets", staticmethod(swap)):
            d, r = self.dispatch(single._Body(self.final))
        self.assert_red(d, r)
        self.assertEqual(r["commit_reason"], "observe_mismatch")
        self.assertEqual(self.final.read_bytes(), GOOD)

    def test_same_bytes_replaced_before_failed_execution_rollback(self):
        original = Isolation.claim_changes
        winner = []

        def swap(iso, *args, **kwargs):
            winner.append(replace_same(self.final))
            return original(iso, *args, **kwargs)

        with patch.object(Isolation, "claim_changes", swap):
            d, r = self.dispatch(single._Body(self.final, exit_code=1))
        self.assert_red(d, r)
        self.assertEqual(r["rolled_back"][0]["action"], "skipped_unknown_author")
        self.assertTrue(self.events("final_unproven"))
        self.assertEqual(self.final.stat().st_ino, winner[0])
        self.assertEqual(self.final.read_bytes(), GOOD)

    def test_failed_execution_reverts_only_its_own_verified_version(self):
        d, r = self.dispatch(single._Body(self.final, exit_code=1))
        self.assert_red(d, r)
        self.assertEqual(r["rolled_back"], [{"final": str(self.final), "action": "restored"}])
        self.assertEqual(self.final.read_bytes(), b"OLD\n")
        self.assertFalse(self.events("direct_write_authorized"))

    def test_pending_terminal_cannot_transfer_to_same_byte_replacement(self):
        d = self.dispatcher(single._Body(self.final))
        original = d.ledger.append

        def defer(event, *args, **kwargs):
            if event == "done":
                raise OSError("defer terminal")
            return original(event, *args, **kwargs)

        with patch.object(d.ledger, "append", defer):
            d.dispatch(self.card(), agent="writer", workdir=str(self.home))
        pending = d._pending_closure_path(single.TASK)
        self.assertTrue(pending.exists())
        replace_same(self.final)
        d._replay_pending_closures(single.TASK)
        self.assertTrue(pending.exists())
        self.assertFalse(self.events("done"))
        self.assertFalse(self.ledger.is_dependency_satisfied(single.TASK))
        self.assertEqual(self.final.read_bytes(), GOOD)

    def test_same_bytes_replaced_after_registration_before_terminal(self):
        original = Dispatcher._close_accepted_version

        def swap(dispatcher, *args, **kwargs):
            registered = original(dispatcher, *args, **kwargs)
            replace_same(self.final)
            return registered

        with patch.object(Dispatcher, "_close_accepted_version", swap):
            d, r = self.dispatch(single._Body(self.final))
        self.assert_red(d, r)
        self.assertEqual(r["commit_reason"], "direct_version_changed")
        self.assertTrue(self.events("accepted_revoked"))
        self.assertEqual(self.final.read_bytes(), GOOD)

    def test_legitimate_direct_version_and_writer_are_bound(self):
        d, r = self.dispatch(single._Body(self.final))
        self.assertEqual(r["verdict"], "pass")
        self.assertTrue(self.ledger.is_dependency_satisfied(single.TASK))
        version = json.loads(d._authority_path(single.TASK).read_text())["version"]
        self.assertEqual(version, r["published_version"])
        self.assertEqual(version["files"][str(self.final)]["sha256"], SHA)
        self.assertEqual(version["direct_stats"][str(self.final)][""], Isolation._stat_fields(self.final))
        self.assertTrue(r["change_classification"][0]["evidence"]["writer_verified"])

    def test_real_cli_can_deliver_with_a_private_writer_receipt(self):
        src = str(Path(__file__).resolve().parents[1] / "src")
        code = (f"import sys; sys.path.insert(0, {src!r}); "
                "from foreman_plane.isolation import write_direct_bytes; "
                f"write_direct_bytes({str(self.final)!r}, {GOOD!r})")
        command = shlex.join([sys.executable, "-B", "-c", code, "{task}"])
        (self.home / "agents.json").write_text(json.dumps({"agents": {"writer": {"command": command}}}))
        config = single.load_config({"FOREMAN_HOME": str(self.home), "FOREMAN_LEASE": "900"})
        r = Dispatcher(config).dispatch(self.card(), agent="writer", workdir=str(self.home))
        self.assertEqual(r["verdict"], "pass", r.get("stderr"))
        self.assertEqual(r["acceptance_sha256"], SHA)


class TreeBindingTests(tree._Case):
    def test_late_child_not_signed_or_removed(self):
        late = self.source / "late.py"
        with before_publish(lambda: late.write_bytes(b"LATE\n")):
            d, r = self.dispatch(tree._DirectTreeBody(self.report, self.source, self.venv))
        self.assertEqual(r["publish_errors"][0]["error"], "direct_version_changed")
        self.assertFalse(self.ledger.is_dependency_satisfied(tree.TASK))
        self.assertFalse(d._authority_path(tree.TASK).exists())
        self.assertFalse(self.events("accepted_version"))
        self.assertEqual(late.read_bytes(), b"LATE\n")

    def test_same_bytes_new_owner_of_one_directory_item(self):
        child = self.source / "new.py"
        with before_publish(lambda: replace_same(child)):
            d, r = self.dispatch(tree._DirectTreeBody(self.report, self.source, self.venv))
        self.assertNotEqual(r["verdict"], "pass")
        self.assertFalse(d._authority_path(tree.TASK).exists())
        self.assertEqual(child.read_bytes(), b"ADDED = True\n")

    def test_late_backup_also_blocks_direct_adoption(self):
        late = self.source / "x.bak-late.py"
        with before_publish(lambda: late.write_bytes(GOOD)):
            d, r = self.dispatch(tree._DirectTreeBody(self.report, self.source, self.venv))
        self.assertNotEqual(r["verdict"], "pass")
        self.assertFalse(d._authority_path(tree.TASK).exists())
        self.assertEqual(late.read_bytes(), GOOD)

    def test_backup_monitored_but_never_delivered(self):
        ws, iso, snapshot, _ = self.directory_probe()
        backup = self.source / "a.bak-demo.py"
        backup.write_bytes(GOOD)
        self.assertIn(backup.name, iso.detect_changes(ws, snapshot)[0]["files"])
        self.assertNotIn(backup.name, iso._tree_manifest(self.source))

    def test_no_acceptance_is_not_green_directory_evidence(self):
        class CodeOnly:
            def run(inner, task, **kwargs):
                (self.source / "old.py").write_bytes(GOOD)
                return RunResult(0)

        card = "\n".join(x for x in self.card().splitlines() if str(self.report) not in x)
        r = Dispatcher(self.config, runner=CodeOnly()).dispatch(card, agent="writer", workdir=str(self.home))
        self.assertNotEqual(r["verdict"], "pass")
        self.assertFalse(self.events("direct_write_authorized"))


class AuxBindingTests(aux._Case):
    def test_aux_collision_does_not_own_replacement_during_compensation(self):
        body = aux.EndToEndTests._CollisionBody(self.final, self.aux)
        d = Dispatcher(self.config, runner=body)
        winner = []
        with before_publish(lambda: winner.append(replace_same(self.final))):
            r = d.dispatch(self.card(), agent="writer", workdir=str(self.home))
        self.assertNotEqual(r["verdict"], "pass")
        self.assertFalse(self.ledger.is_dependency_satisfied(aux.TASK))
        self.assertEqual(self.final.read_bytes(), GOOD)
        self.assertEqual(self.final.stat().st_ino, winner[0])
        self.assertEqual(self.aux.read_bytes(), b"OLD\n")
        self.assertFalse(r["rolled_back"])

    def test_aux_replaced_during_switch_cannot_be_rolled_back(self):
        body = aux.EndToEndTests._CollisionBody(self.final, self.aux)
        d = Dispatcher(self.config, runner=body)
        original = os.replace
        winner = []

        def switch(src, dst, *args, **kwargs):
            result = original(src, dst, *args, **kwargs)
            if Path(dst) == self.aux and Path(src).name.startswith(".foreman-publish-"):
                winner.append(replace_same(self.aux))
            return result

        with patch.object(os, "replace", switch):
            r = d.dispatch(self.card(), agent="writer", workdir=str(self.home))
        self.assertNotEqual(r["verdict"], "pass")
        self.assertEqual(self.aux.stat().st_ino, winner[0])
        self.assertEqual(self.aux.read_bytes(), GOOD)
        self.assertEqual(self.final.read_bytes(), GOOD)
        self.assertFalse(d._authority_path(aux.TASK).exists())

    def test_aux_collision_with_verified_owner_still_passes(self):
        body = aux.EndToEndTests._CollisionBody(self.final, self.aux)
        r = Dispatcher(self.config, runner=body).dispatch(self.card(), agent="writer", workdir=str(self.home))
        self.assertTrue(self.ledger.is_dependency_satisfied(aux.TASK))
        self.assertEqual(r["verdict"], "pass")
        self.assertEqual(self.aux.read_bytes(), GOOD)
        self.assertEqual(self.final.read_bytes(), GOOD)
        self.assertTrue(r["change_classification"][0]["evidence"]["body_digest_match"])
