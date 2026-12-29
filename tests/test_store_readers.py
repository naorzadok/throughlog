"""Every page, run and check that reads captured days, on days held by the database."""

from __future__ import annotations

import contextlib
import io
import json
import unittest
from unittest import mock

from tests.test_database import DAY, at, focus, save as save_in
from tests.test_store_reading import Reading

from throughlog import adopt, blocks, cli, daystatus, server, store, synthesize as syn
from throughlog.privacy import gate, inventory
from throughlog.schema import NormalizedEvent
from throughlog.timeline import load_jsonl, save_count

LABEL = f"{DAY[:4]}-{DAY[4:6]}-{DAY[6:]}"
REPO = "C:/dev/gear"
PROJECTS = [{"id": "gear", "name": "Gear", "signals": {"paths": [REPO]}}]


def save(n: int, seconds: float = 0, path: str = f"{REPO}/app.py", **kw) -> dict:
    return save_in(n, seconds, path, **kw)


def commit(n: int, seconds: float) -> dict:
    return {**focus(n, seconds), "event_id": f"gitc-{n}", "type": "GIT_COMMIT",
            "payload": {"repo": REPO, "sha": f"{n:040x}", "message": f"change {n}"}}


def quiet(fn, *args):
    said = io.StringIO()
    with contextlib.redirect_stdout(said):
        out = fn(*args)
    return out, said.getvalue()


class Stored(Reading):
    """A day with ordinary saves, a CAD part, build output and a commit."""

    def sample(self) -> list[dict]:
        return [save(1, 0), save(2, 60), commit(3, 90), save(4, 120),
                save(5, 200, f"{REPO}/parts/shaft.sldprt"),
                save(6, 210, f"{REPO}/data/torque.csv", action="deleted"),
                *(save(10 + i, 300 + i, f"{REPO}/build/{i}.o", generated=True)
                  for i in range(4))]

    def journal(self, name: str) -> dict[str, str]:
        out = self.dir / name
        events, _ = quiet(cli.gather_events, store.captured_days(self.events_dir))
        cli.run_pipeline(events, PROJECTS, journal_dir=out, client=None, today=LABEL)
        return {str(p.relative_to(out)): p.read_text("utf-8")
                for p in out.rglob("*") if p.suffix in (".md", ".json")
                and p.name != "day_status.json"}


class Journals(Stored):
    def test_the_journal_is_the_same_wherever_the_day_is_held(self) -> None:
        sample = self.sample()             # once: each event carries when it was made
        self.day_file(sample)
        from_files = self.journal("a")
        self.stored(sample)
        self.assertEqual(self.journal("b"), from_files)
        self.file.unlink()
        self.assertEqual(self.journal("c"), from_files)
        archive = next(t for n, t in from_files.items() if "archive" in n)
        for line in ("- app.py", "- parts/shaft.sldprt", "- data/torque.csv",
                     "### Generated files: 4", "- build \u2014 4 saves"):
            self.assertIn(line, archive)

    def test_build_output_outside_the_project_folder_is_not_named(self) -> None:
        self.stored(self.sample())
        events, _ = quiet(cli.gather_events, [self.file])
        text = syn.build_archive_section(LABEL, events)
        self.assertIn("### Generated files: 4", text)
        self.assertNotIn("- build", text)

    def test_a_run_of_saves_keeps_its_counts_and_its_end(self) -> None:
        self.stored(self.sample()[:2] + self.sample()[3:])
        events, _ = quiet(cli.gather_events, [self.file])
        text = syn._raw_day_block(events, [REPO])
        self.assertIn("app.py x3", text)
        self.assertIn("5 file changes", text)
        self.assertIn(f"{at(0)[11:16]}-{at(210)[11:16]}", text)
        self.assertNotIn("build", text)

    def test_a_long_stretch_of_saves_does_not_count_as_a_break(self) -> None:
        saves = [save(i, i * 600) for i in range(9)] + [save(20, 5000, f"{REPO}/b.py")]
        self.stored(saves)
        events, _ = quiet(cli.gather_events, [self.file])
        self.assertEqual(len(syn._day_segments(events, [REPO])), 1)

    def test_a_day_the_database_cannot_give_is_said(self) -> None:
        self.day_file([focus(1)])
        self.path.write_bytes(b"not a database" * 100)
        events, said = quiet(cli.gather_events, [self.file])
        self.assertEqual(len(events), 1)
        self.assertIn("database", said)

    def test_the_default_window_includes_days_only_in_the_database(self) -> None:
        self.stored(self.sample())
        with mock.patch("throughlog.config.data_dir", return_value=self.dir):
            self.assertEqual([p.stem for p in store.captured_days(self.events_dir)], [DAY])
        self.assertGreater(daystatus.day_sizes([self.file])[DAY], 0)
        self.assertEqual(daystatus.day_sizes([self.events_dir / "20200101.jsonl"]), {})


class Pages(Stored):
    def test_pages_show_a_day_that_is_only_in_the_database(self) -> None:
        self.stored(self.sample())
        self.assertEqual(list(server.day_files(self.dir)), [DAY])
        text = server.timeline_html([NormalizedEvent.from_dict(e)
                                     for e in load_jsonl(self.file)])
        self.assertIn("4 saves", text)
        self.assertIn("app.py x3", text)

    def test_a_block_counts_saves_and_reaches_the_last_one(self) -> None:
        self.stored([save(i, i * 600) for i in range(4)])
        block, = blocks.build_blocks([NormalizedEvent.from_dict(e)
                                      for e in load_jsonl(self.file)])
        self.assertEqual((block.files, block.events, block.duration_sec), (4, 4, 1800.0))

    def test_adopting_knows_the_commits_in_the_database(self) -> None:
        self.stored(self.sample())
        self.assertEqual(adopt.existing_commit_ids(self.events_dir), {"gitc-3"})

    def test_a_count_that_makes_no_sense_is_one_save(self) -> None:
        self.assertEqual([save_count({"saves": v}) for v in (3, 0, -1, "x", None, [2])],
                         [3, 1, 1, 1, 1, 1])


class Audit(Stored):
    KEY = "ghp_" + "a1B2" * 9

    def audit(self, *extra: str) -> tuple[int, str]:
        return quiet(gate._audit_main, ["--audit", str(self.file), *extra])

    def leaking(self) -> dict:
        ev = focus(1)
        ev["event_id"] = "id-zebra-lantern"
        ev["payload"].update(anchor=f"zebra lantern {self.KEY}", zebra=self.KEY)
        return ev

    def test_no_captured_text_is_printed(self) -> None:
        self.day_file([self.leaking(), save(2, 5)], '{"cut": "zebra ' + self.KEY + "\n")
        self.stored([self.leaking(), save(2, 5)])
        code, said = self.audit("--no-inventory")
        self.assertEqual(code, 1)
        for part in ("LEAK line 1", "LEAK damaged line 3", "LEAK database record 1",
                     "anchor", "another field"):
            self.assertIn(part, said)
        for hidden in ("zebra", "a1B2", "app.py"):
            self.assertNotIn(hidden, said)

    def test_a_day_only_in_the_database_is_checked(self) -> None:
        self.stored([focus(1), save(2, 5, f"{REPO}/{self.KEY}.py")])
        code, said = self.audit()
        self.assertEqual(code, 1)
        self.assertIn("audited events     : 2", said)
        self.assertNotIn(self.KEY, said)
        self.path.unlink()
        for side in self.dir.glob(store.DB_NAME + "-*"):
            side.unlink()
        self.assertEqual(self.audit()[0], 2)

    def test_an_unreadable_database_is_never_called_clean(self) -> None:
        self.day_file([focus(1)])
        self.path.write_bytes(b"not a database" * 100)
        code, said = self.audit()
        self.assertEqual(code, 2)
        self.assertNotIn("CLEAN", said)

    def test_a_field_that_should_not_be_there_is_flagged_on_any_save(self) -> None:
        first = save(1, 0)
        first["payload"]["diff"] = "+x"
        self.day_file([first, save(2, 5)])
        self.assertIn("diff", self.audit()[1].split("data inventory")[1])

    def test_the_inventory_counts_saves(self) -> None:
        self.stored(self.sample())
        inv = inventory.scan_events_dir(self.events_dir)
        self.assertEqual((inv.events, inv.types["FILE_CHANGE"]), (10, 9))
        for key in ("saves", "actions", "until", "folder"):
            self.assertIn(key, inventory.KEY_MEANING)


if __name__ == "__main__":
    unittest.main()
