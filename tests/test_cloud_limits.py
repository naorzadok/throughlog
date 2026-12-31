"""Only content of a tracked project may reach a cloud model.

Every test plants a title that belongs to no project and reads each prompt that was sent.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from throughlog import appconfig, ask, cli, config as cfgmod, onboard, synthesize
from throughlog.categorize import categorize_events
from throughlog.llm.client import LLMClient, LLMConfig, leaves_computer
from throughlog.privacy.titles import for_cloud
from throughlog.schema import FOCUS_SESSION, NARRATION, make_event
from throughlog.synthesize import SynthesisOptions

SECRET = "Divorce lawyer appointment"
TS = "2026-06-24T10:00:00+03:00"


def _project(pid: str, *keywords: str) -> dict:
    return {"id": pid, "name": pid.title(), "status": "active",
            "signals": {"keywords": list(keywords)}}


PROJECTS = [_project("bridge", "girder", "bolted"), _project("tunnel", "lining", "bolted")]


class Recorder:
    """A model that keeps every prompt it is sent. Counts as a cloud one unless told."""

    def __init__(self, reply: str = "Prose.", *, cloud: bool = True) -> None:
        self.reply, self.leaves_computer = reply, cloud
        self.prompts: list[str] = []

    def chat(self, system: str, user: str, **_kw) -> str:
        self.prompts.append(system + "\n" + user)
        return self.reply

    @property
    def sent(self) -> str:
        return "\n".join(self.prompts)


def focus(title: str, *satellites: str, process: str = "cad.exe", ts: str = TS):
    return make_event(FOCUS_SESSION, kind="os", adapter="os_focus", ts_wall=ts, payload={
        "anchor": title, "process": process, "duration_sec": 600, "active_file": None,
        "satellites": [{"title": s, "process": "browser.exe"} for s in satellites]})


class WhereAPromptGoes(unittest.TestCase):
    @staticmethod
    def _client(**kw) -> LLMClient:
        return LLMClient(LLMConfig(**{"api_key": "k", "model": "m", **kw}))

    def test_cloud_leaves_and_local_does_not(self):
        self.assertTrue(leaves_computer(self._client(base_url="https://example.com/v1")))
        self.assertFalse(leaves_computer(self._client(
            mode="local", local_endpoint="http://127.0.0.1:11434", local_model="m")))

    def test_hybrid_counts_as_cloud(self):
        self.assertTrue(leaves_computer(self._client(
            mode="hybrid", local_endpoint="http://127.0.0.1:11434", local_model="m",
            base_url="https://example.com/v1", model_fallback="big")))

    def test_a_local_server_that_forwards_to_the_cloud_counts_as_cloud(self):
        for model in ("big:120b-cloud", "big:cloud"):
            self.assertTrue(leaves_computer(self._client(
                mode="local", local_endpoint="http://127.0.0.1:11434", local_model=model)))

    def test_an_unknown_client_counts_as_cloud(self):
        self.assertTrue(leaves_computer(object()))


class Categorize(unittest.TestCase):
    def test_unmatched_events_are_never_sent(self):
        note = make_event(NARRATION, kind="intent", adapter="narration",
                          payload={"note": SECRET}, ts_wall=TS)
        events = [focus(SECRET), note]
        model = Recorder()
        categorize_events(events, PROJECTS, client=model)
        self.assertEqual(model.prompts, [])
        self.assertEqual({e.attribution.method for e in events}, {"needs_review"})

    def test_a_tie_between_projects_is_sent_without_what_was_open_behind_it(self):
        ev = focus("bolted joint", SECRET, "bolted notes")
        model = Recorder(json.dumps({"assignments": [
            {"index": 0, "project_id": "bridge", "confidence": 0.9}]}))
        categorize_events([ev], PROJECTS, client=model)
        self.assertEqual(ev.attribution.project_id, "bridge")
        self.assertIn("bolted joint", model.sent)
        self.assertIn("bolted notes", model.sent)
        self.assertNotIn(SECRET, model.sent)

    def test_a_tie_that_comes_from_the_windows_behind_does_not_send_the_one_in_front(self):
        model = Recorder()
        categorize_events([focus(SECRET, "bolted notes")], PROJECTS, client=model)
        self.assertNotIn(SECRET, model.sent)

    def test_a_local_model_still_gets_unmatched_events(self):
        model = Recorder(cloud=False)
        categorize_events([focus(SECRET)], PROJECTS, client=model)
        self.assertIn(SECRET, model.sent)


class Pipeline(unittest.TestCase):
    def test_no_prompt_of_a_full_run_holds_the_title(self):
        events = [focus("girder drawing", SECRET), focus(SECRET, process="browser.exe"),
                  focus("bolted joint", SECRET), focus("lining plan"),
                  focus(SECRET, "girder notes", process="browser.exe")]
        model = Recorder()
        with tempfile.TemporaryDirectory() as d:
            cli.run_pipeline(events, PROJECTS, journal_dir=d, client=model, today="2026-06-24",
                             options=SynthesisOptions(write_entries=True,
                                                      summary_cadence="weekly"))
            journal = "".join(p.read_text(encoding="utf-8") for p in Path(d).rglob("*.*"))
        self.assertNotIn(SECRET, journal)
        self.assertGreater(len(model.prompts), 3)
        self.assertIn("girder drawing", model.sent)
        self.assertNotIn(SECRET, model.sent)


class Journal(unittest.TestCase):
    """The journal can hold projects that are no longer tracked."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self._write("project_bridge/archive.md",
                    f"---\n## 2026-06-24\n- girder work — also: {SECRET}, Music\n")
        self._write("project_old/archive.md", f"---\n## 2026-06-24\n- girder {SECRET}\n")
        self._write("daily.md", f"---\n## 2026-06-24\n**old** — girder {SECRET}\n")

    def _write(self, name: str, text: str) -> None:
        path = self.dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def _ask(self, model, projects):
        return ask.answer("girder", ask.load_corpus(self.dir), model, projects=projects)

    def _summary(self, model, projects):
        return synthesize.summarize_period(self.dir, "2026-W26", "week",
                                           client=model, projects=projects)

    def test_ask_sends_only_tracked_projects(self):
        model = Recorder()
        self.assertTrue(self._ask(model, PROJECTS).used_llm)
        self.assertIn("girder work", model.sent)
        self.assertNotIn(SECRET, model.sent)

    def test_ask_sends_shared_files_when_every_project_is_tracked(self):
        model = Recorder()
        self._ask(model, PROJECTS + [_project("old")])
        self.assertIn("**old**", model.sent)

    def test_ask_with_nothing_to_send_shows_the_sections_and_says_why(self):
        for projects in ([], None):
            model = Recorder()
            answer = self._ask(model, projects)
            self.assertEqual(model.prompts, [])
            self.assertFalse(answer.used_llm)
            self.assertIn("girder", answer.text)
            self.assertIn("nothing was sent", answer.note)

    def test_a_project_file_without_a_list_counts_as_unknown(self):
        path = self.dir / "projects.json"
        with mock.patch.object(cfgmod, "PROJECTS_PATH", path):
            for text, known in (("{}", None), ('{"projects": null}', None),
                                ('{"projects": []}', [])):
                path.write_text(text, encoding="utf-8")
                self.assertEqual(cfgmod.registered_projects(), known)
                model = Recorder()
                self._ask(model, cfgmod.registered_projects())
                self._summary(model, cfgmod.registered_projects())
                self.assertEqual(model.prompts, [])

    def test_ask_with_a_local_model_uses_everything(self):
        model = Recorder(cloud=False)
        self._ask(model, None)
        self.assertIn(SECRET, model.sent)

    def test_summary_sends_only_tracked_projects_and_keeps_the_rest(self):
        model = Recorder("The week.")
        body, err = self._summary(model, PROJECTS)
        self.assertIsNone(err)
        self.assertNotIn(SECRET, model.sent)
        self.assertIn("The week.", body)
        self.assertIn("## old", body)

    def test_summary_sends_nothing_when_the_project_list_is_unknown(self):
        model = Recorder()
        body, err = self._summary(model, None)
        self.assertEqual(model.prompts, [])
        self.assertIn("## bridge", body)
        self.assertIn("project list", err)


class RawSessions(unittest.TestCase):
    """A day no model wrote up is a list of windows, in the archive and as its entry. A local
    model may have given one of them to a project; a cloud model still may not see it."""

    RAW = ("---\n## 2026-06-24\n\n### Sessions\n"
           f"- 10:00 — {SECRET} (600s, active) — planning\n"
           "- 10:20 — girder drawing (300s, active) — also: Music\n"
           "- 10:30 — cad.exe (60s)\n\n"
           "### Commits\n- 11:00 — raise the timeout (30s) [me]\n\n---\n")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.raw = self.RAW
        self.file = self.dir / "project_bridge" / "entries" / "2026-06.md"
        self.file.parent.mkdir(parents=True)
        self.file.write_text(self.raw, encoding="utf-8")

    def _check(self, model):
        self.assertTrue(model.prompts)
        self.assertNotIn(SECRET, model.sent)
        self.assertNotIn("planning", model.sent)
        self.assertIn("- 10:00 — a window (600s, active)", model.sent)
        self.assertIn("girder drawing (300s, active)", model.sent)
        self.assertIn("- 10:30 — cad.exe (60s)", model.sent)
        self.assertEqual(self.file.read_text(encoding="utf-8"), self.raw)

    def test_the_period_summary_does_not_send_an_outside_title(self):
        model = Recorder()
        synthesize.summarize_period(self.dir, "2026-W26", "week", client=model,
                                    projects=PROJECTS)
        self._check(model)
        self.assertIn("raise the timeout (30s)", model.sent)

    def test_ask_does_not_send_an_outside_title(self):
        model = Recorder()
        ask.answer("girder", ask.load_corpus(self.dir), model, projects=PROJECTS)
        self._check(model)

    def test_records_that_arrived_later_are_judged_too(self):
        text = self.raw.replace("### Sessions", "### Records that arrived later\n\n#### Sessions")
        self.file.write_text(text, encoding="utf-8")
        model = Recorder()
        synthesize.summarize_period(self.dir, "2026-W26", "week", client=model,
                                    projects=PROJECTS)
        self.assertNotIn(SECRET, model.sent)

    def test_a_title_with_a_line_break_stays_one_line_of_the_list(self):
        titles_ = ["holiday\n# plans", "holiday\r\n--- photos", "app work\n## 2026-01-01"]
        section = synthesize.build_archive_section("2026-06-24", [
            make_event(FOCUS_SESSION, kind="os", adapter="os_focus",
                       ts_wall=f"2026-06-24T10:0{n}:00+03:00",
                       payload={"anchor": t, "duration_sec": 60,
                                "satellites": [{"title": t}],
                                "intent": {"label": t}}) for n, t in enumerate(titles_)])
        rows = [ln for ln in section.splitlines() if ln.startswith("- 10:")]
        self.assertEqual([r.count("holiday") for r in rows], [3, 3, 0])
        self.assertNotIn("\n# plans", section)
        self.assertNotIn("\n## 2026-01-01", section)

    def test_an_older_archive_with_such_a_title_sends_none_after_it(self):
        text = ("### Sessions\n- 10:00 — first\n# half (60s)\n- 10:01 — holiday photos (60s)\n\n"
                "### Commits\n- 10:02 — kept\n")
        got = for_cloud(text, lambda _type, _payload: False)
        self.assertNotIn("holiday", got)
        self.assertNotIn("half", got)
        self.assertIn("### Commits\n- 10:02 — kept", got)

    def test_a_title_a_local_model_assigned_stays_here_after_a_switch_to_the_cloud(self):
        local = Recorder(json.dumps({"assignments": [
            {"index": 0, "project_id": "bridge", "confidence": 0.9}]}), cloud=False)
        with tempfile.TemporaryDirectory() as d:
            cli.run_pipeline([focus(SECRET), focus("girder drawing")], PROJECTS,
                             journal_dir=d, client=local, today="2026-06-24")
            archive = (Path(d) / "project_bridge" / "archive.md").read_text(encoding="utf-8")
            self.assertIn(SECRET, archive)
            cloud = Recorder()
            ask.answer("girder drawing", ask.load_corpus(d), cloud, projects=PROJECTS)
            synthesize.summarize_period(d, "2026-W26", "week", client=cloud,
                                        projects=PROJECTS)
        self.assertEqual(len(cloud.prompts), 2)
        self.assertNotIn(SECRET, cloud.sent)


class Enrichment(unittest.TestCase):
    """A folder is sent to a model only once it is a tracked project."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "repos" / "bridge"
        (self.repo / ".git").mkdir(parents=True)
        (self.repo / "README.md").write_text("# Bridge\n", encoding="utf-8")
        self.list = Path(tmp.name) / "projects.json"
        self.reply = '{"description":"Enriched."}'

    def _saved(self) -> list[dict]:
        return json.loads(self.list.read_text(encoding="utf-8"))["projects"]

    def _model(self, **kw) -> Recorder:
        test = self

        class Model(Recorder):
            def chat(self, *a, **k):
                self.registered = test.list.exists() and len(test._saved())
                return super().chat(*a, **k)
        return Model(self.reply, **kw)

    def test_init_registers_first(self):
        model = self._model()
        found, _, _ = onboard.init_registry(self.repo.parent, self.list, client=model)
        self.assertEqual(model.registered, 1)
        self.assertEqual(found[0]["description"], "Enriched.")
        self.assertEqual(self._saved(), found)

    def test_a_dry_run_sends_nothing_to_the_cloud(self):
        model = self._model()
        onboard.init_registry(self.repo.parent, self.list, client=model, dry_run=True)
        self.assertEqual(model.prompts, [])
        self.assertFalse(self.list.exists())

    def test_add_project_registers_first(self):
        model = self._model()
        entry = appconfig.add_project(self.repo, projects_path=self.list, client=model)
        self.assertEqual(model.registered, 1)
        self.assertEqual(self._saved(), [entry])
        self.assertEqual(entry["description"], "Enriched.")

    def test_a_project_stays_registered_when_the_second_save_fails(self):
        model = self._model()
        real, saves = onboard.safejson.write_atomic, []

        def save(path, data):
            saves.append(path)
            if len(saves) == 2:
                raise OSError("full")
            real(path, data)
        with mock.patch.object(onboard.safejson, "write_atomic", side_effect=save):
            entry = appconfig.add_project(self.repo, projects_path=self.list, client=model)
        self.assertEqual(len(saves), 2)
        self.assertEqual(self._saved(), [entry])


if __name__ == "__main__":
    unittest.main()
