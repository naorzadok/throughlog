"""A day folds into blocks — and the folding never invents time or hides work."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from throughlog import blocks
from throughlog.schema import (
    AGENT_REPORT, CLIPBOARD, DEEP_WORK, FILE_CHANGE, FOCUS_SESSION, GIT_COMMIT,
    IDLE_END, IDLE_START, LONG_RUN, NARRATION, SHELL_COMMAND, make_event,
)

DAY = "2026-08-09"


def at(hhmm: str) -> str:
    return f"{DAY}T{hhmm}:00+03:00"


def ev(etype, hhmm, *, project=None, **payload):
    e = make_event(etype, kind="os", adapter="test", payload=payload,
                   ts_wall=at(hhmm))
    if project:
        e.attribution.project_id = project
    return e


def focus(hhmm, minutes, *, project=None, anchor="main.py - VS Code",
          process="code.exe", **extra):
    return ev(FOCUS_SESSION, hhmm, project=project, anchor=anchor,
              process=process, duration_sec=minutes * 60, **extra)


def kinds(bs):
    return [b.kind for b in bs]


class Folding(unittest.TestCase):
    def test_a_quiet_hour_is_one_block(self):
        [b] = blocks.build_blocks([
            focus("09:00", 20, project="tl"),
            focus("09:20", 20, project="tl"),
            focus("09:40", 20, project="tl"),
        ])
        self.assertEqual((b.project_id, b.kind), ("tl", blocks.KIND_WORK))
        self.assertEqual(b.duration_sec, 3600)
        self.assertEqual(b.active_sec, 3600)
        self.assertEqual(b.events, 3)

    def test_a_long_gap_starts_a_new_block(self):
        bs = blocks.build_blocks([focus("09:00", 10, project="tl"),
                                  focus("11:00", 10, project="tl")])
        self.assertEqual(len(bs), 2)

    def test_a_short_gap_does_not(self):
        # Ten minutes of reading is still the same sitting; fifteen is the line.
        bs = blocks.build_blocks([focus("09:00", 10, project="tl"),
                                  focus("09:20", 10, project="tl")])
        self.assertEqual(len(bs), 1)

    def test_switching_project_splits(self):
        bs = blocks.build_blocks([focus("09:00", 10, project="tl"),
                                  focus("09:10", 10, project="foldio")])
        self.assertEqual([b.project_id for b in bs], ["tl", "foldio"])

    def test_a_meeting_splits_the_same_project(self):
        bs = blocks.build_blocks([
            focus("09:00", 30, project="tl"),
            focus("09:30", 60, project="tl", anchor="Zoom Meeting",
                  process="Zoom.exe"),
            focus("10:30", 30, project="tl"),
        ])
        self.assertEqual(kinds(bs), [blocks.KIND_WORK, blocks.KIND_MEETING,
                                     blocks.KIND_WORK])
        self.assertEqual(bs[1].duration_sec, 3600)

    def test_review_and_docs_are_their_own_kinds(self):
        bs = blocks.build_blocks([
            focus("09:00", 20, project="tl",
                  anchor="Add a gate · Pull Request #7", process="chrome.exe"),
            focus("09:20", 20, project="tl",
                  anchor="Design notes - Notion", process="Notion.exe"),
        ])
        self.assertEqual(kinds(bs), [blocks.KIND_REVIEW, blocks.KIND_DOCS])

    def test_blocks_come_back_in_start_order_whatever_order_they_arrived(self):
        bs = blocks.build_blocks([focus("14:00", 10, project="tl"),
                                  focus("09:00", 10, project="tl")])
        self.assertEqual([b.start[11:16] for b in bs], ["09:00", "14:00"])

    def test_no_events_is_no_blocks(self):
        self.assertEqual(blocks.build_blocks([]), [])
        self.assertEqual(blocks.build_blocks(None), [])


class Counting(unittest.TestCase):
    def test_saves_commits_and_commands_are_counted_into_the_session(self):
        [b] = blocks.build_blocks([
            focus("09:00", 60, project="tl"),
            ev(FILE_CHANGE, "09:05", project="tl", path="~/dev/tl/a.py"),
            ev(FILE_CHANGE, "09:06", project="tl", path="~/dev/tl/b.py"),
            ev(GIT_COMMIT, "09:30", project="tl", message="ship it"),
            ev(SHELL_COMMAND, "09:40", project="tl", command="pytest",
               tool="pytest", duration_sec=30, repeats=12),
        ])
        self.assertEqual((b.files, b.commits, b.commands), (2, 1, 12))
        self.assertEqual(b.events, 5)

    def test_build_output_is_not_a_file_you_touched(self):
        [b] = blocks.build_blocks([
            focus("09:00", 30, project="tl"),
            ev(FILE_CHANGE, "09:05", project="tl", path="~/dev/tl/src/a.py"),
            ev(FILE_CHANGE, "09:06", project="tl",
               path="~/dev/tl/app/build/intermediates/x.dex"),
            ev(FILE_CHANGE, "09:07", project="tl",
               path="~/dev/tl/src/a.py.tmp.19992.27f0a4208a9d"),
        ])
        self.assertEqual(b.files, 1)

    def test_generated_churn_alone_makes_no_block_at_all(self):
        # Gradle running at 3am is not a stretch of work with a shape.
        self.assertEqual(blocks.build_blocks([
            ev(FILE_CHANGE, "03:00", path="~/dev/tl/app/build/a.dex"),
            ev(FILE_CHANGE, "03:01", path="~/dev/tl/app/build/b.dex"),
        ]), [])

    def test_active_time_is_sessions_only_while_the_span_covers_the_gap(self):
        [b] = blocks.build_blocks([focus("09:00", 10, project="tl"),
                                   focus("09:20", 10, project="tl")])
        self.assertEqual(b.active_sec, 1200)      # what a timesheet adds up
        self.assertEqual(b.duration_sec, 1800)    # what a ribbon draws


class Away(unittest.TestCase):
    def test_idle_is_its_own_block_and_breaks_the_work_around_it(self):
        bs = blocks.build_blocks([
            focus("09:00", 30, project="tl"),
            ev(IDLE_START, "09:30"),
            ev(IDLE_END, "11:00", away_sec=5400),
            focus("11:00", 30, project="tl"),
        ])
        self.assertEqual(kinds(bs), [blocks.KIND_WORK, blocks.KIND_IDLE,
                                     blocks.KIND_WORK])
        self.assertEqual(bs[1].duration_sec, 5400)

    def test_an_idle_end_alone_still_draws_the_hours_it_reports(self):
        # The day file opens mid-idle: the stretch began before midnight and
        # there is no IDLE_START in this file at all.
        [b] = blocks.build_blocks([ev(IDLE_END, "08:00", away_sec=3600)])
        self.assertEqual(b.kind, blocks.KIND_IDLE)
        self.assertEqual(b.start[11:16], "07:00")

    def test_a_long_idle_stretch_is_not_split_by_its_own_length(self):
        [b] = blocks.build_blocks([ev(IDLE_START, "12:00"),
                                   ev(IDLE_END, "17:00", away_sec=18000)])
        self.assertEqual(b.duration_sec, 18000)

    def test_a_save_during_idle_does_not_quietly_turn_away_into_working(self):
        bs = blocks.build_blocks([
            ev(IDLE_START, "12:00"),
            ev(FILE_CHANGE, "12:30", project="tl", path="~/dev/tl/a.py"),
            ev(IDLE_END, "13:00", away_sec=3600),
        ])
        self.assertEqual(sorted(kinds(bs)), [blocks.KIND_IDLE, blocks.KIND_WORK])
        idle = [b for b in bs if b.kind == blocks.KIND_IDLE][0]
        self.assertEqual(idle.files, 0)

    def test_a_denylisted_app_is_a_private_block_not_a_gap(self):
        [b] = blocks.build_blocks([
            ev(FOCUS_SESSION, "14:00", duration_sec=1800, private=True,
               mode="READING"),
        ])
        self.assertEqual(b.kind, blocks.KIND_PRIVATE)
        self.assertEqual(b.duration_sec, 1800)


class MachineAndAgents(unittest.TestCase):
    def test_the_antivirus_is_not_a_block(self):
        self.assertEqual(blocks.build_blocks([
            ev(LONG_RUN, "01:00", process="MsMpEng.exe", duration_sec=28800)]), [])

    def test_but_its_hours_are_still_reported(self):
        shape = blocks.day_shape(DAY, [
            ev(LONG_RUN, "01:00", process="MsMpEng.exe", duration_sec=28800),
            focus("09:00", 30, project="tl"),
        ])
        self.assertEqual(shape.machine_sec, 28800)
        self.assertEqual(len(shape.blocks), 1)
        self.assertEqual(shape.active_sec, 1800)

    def test_real_unattended_compute_is_a_block_of_its_own(self):
        [b] = blocks.build_blocks([
            ev(LONG_RUN, "22:00", project="tl", process="python",
               cmdline="python src/train.py", duration_sec=7200)])
        self.assertEqual(b.kind, blocks.KIND_RUN)

    def test_but_a_training_job_is_not_hours_you_worked(self):
        # A real store day claimed 19h54m "active" off one overnight run.
        shape = blocks.day_shape(DAY, [
            ev(LONG_RUN, "02:00", project="tl", process="python",
               cmdline="python src/train.py", duration_sec=19 * 3600),
            focus("09:00", 30, project="tl"),
        ])
        self.assertEqual(shape.active_sec, 1800)

    def test_nor_is_an_agent_run(self):
        shape = blocks.day_shape(DAY, [
            ev(AGENT_REPORT, "02:00", project="tl", summary="migrated")])
        self.assertEqual(shape.active_sec, 0)

    def test_private_time_is_still_your_time(self):
        shape = blocks.day_shape(DAY, [
            ev(FOCUS_SESSION, "14:00", duration_sec=1800, private=True)])
        self.assertEqual(shape.active_sec, 1800)

    def test_an_agent_working_while_you_were_away_is_visible_as_such(self):
        bs = blocks.build_blocks([
            ev(IDLE_START, "12:00"),
            ev(AGENT_REPORT, "12:30", project="tl", summary="migrated the schema"),
            ev(IDLE_END, "14:00", away_sec=7200),
        ])
        self.assertIn(blocks.KIND_AGENT, kinds(bs))
        self.assertIn(blocks.KIND_IDLE, kinds(bs))


class Attribution(unittest.TestCase):
    def test_an_unattributed_detour_does_not_shatter_the_day(self):
        [b] = blocks.build_blocks([
            focus("09:00", 20, project="tl"),
            ev(CLIPBOARD, "09:20", kind="url"),
            ev(NARRATION, "09:25", note="stuck on the gate"),
            focus("09:30", 20, project="tl"),
        ])
        self.assertEqual(b.project_id, "tl")
        self.assertEqual(b.events, 4)

    def test_an_open_block_adopts_the_first_project_that_identifies_it(self):
        [b] = blocks.build_blocks([
            focus("09:00", 20),                        # nothing matched yet
            focus("09:20", 20, project="tl"),
        ])
        self.assertEqual(b.project_id, "tl")

    def test_a_named_project_still_splits_from_a_different_named_one(self):
        bs = blocks.build_blocks([focus("09:00", 20, project="tl"),
                                  focus("09:20", 20, project="foldio"),
                                  focus("09:40", 20, project="tl")])
        self.assertEqual([b.project_id for b in bs], ["tl", "foldio", "tl"])

    def test_a_point_event_does_not_cut_a_meeting_into_three(self):
        [b] = blocks.build_blocks([
            focus("09:00", 60, project="tl", anchor="Zoom Meeting",
                  process="Zoom.exe"),
            ev(FILE_CHANGE, "09:30", project="tl", path="~/dev/tl/notes.md"),
        ])
        self.assertEqual(b.kind, blocks.KIND_MEETING)
        self.assertEqual(b.files, 1)


class Time(unittest.TestCase):
    def test_an_unparseable_timestamp_is_never_placed_at_an_invented_hour(self):
        bs = blocks.build_blocks([
            focus("09:00", 20, project="tl"),
            make_event(FILE_CHANGE, kind="fs", adapter="test",
                       payload={"path": "~/dev/tl/a.py"}, ts_wall="not a time"),
        ])
        self.assertEqual(len(bs), 1)
        self.assertEqual(bs[0].files, 0)

    def test_a_skewed_agent_clock_lands_where_the_work_happened(self):
        e = ev(AGENT_REPORT, "18:00", project="tl", summary="done")
        e.clock_offset_sec = 3600.0          # its clock runs an hour fast
        [b] = blocks.build_blocks([e])
        self.assertEqual(b.start[11:16], "17:00")

    def test_the_ended_stamp_wins_over_a_stale_duration(self):
        [b] = blocks.build_blocks([
            ev(FOCUS_SESSION, "09:00", project="tl", anchor="a", process="code.exe",
               duration_sec=60, ended=at("10:00"))])
        self.assertEqual(b.duration_sec, 3600)

    def test_a_naive_timestamp_does_not_crash_or_reorder_the_day(self):
        e = make_event(FOCUS_SESSION, kind="os", adapter="test",
                       payload={"anchor": "a", "process": "code.exe",
                                "duration_sec": 600},
                       ts_wall="2026-08-09T09:00:00")
        [b] = blocks.build_blocks([e])
        self.assertEqual(b.duration_sec, 600)

    def test_a_junk_duration_is_zero_not_a_crash(self):
        [b] = blocks.build_blocks([
            ev(DEEP_WORK, "09:00", project="tl", anchor="a", process="x.exe",
               duration_sec="soon")])
        self.assertEqual((b.duration_sec, b.active_sec), (0, 0))


class DayWindow(unittest.TestCase):
    def test_a_week_of_away_does_not_back_date_across_the_days_it_missed(self):
        # The machine was off since last Tuesday; one IDLE_END reports all of it.
        shape = blocks.day_shape(DAY, [ev(IDLE_END, "18:00", away_sec=372_000),
                                       focus("18:00", 30, project="tl")])
        idle = [b for b in shape.blocks if b.kind == blocks.KIND_IDLE][0]
        self.assertEqual(idle.start[:10], DAY)
        self.assertEqual(idle.start[11:16], "00:00")
        self.assertEqual(idle.duration_sec, 18 * 3600)

    def test_a_session_running_past_midnight_ends_at_midnight(self):
        [b] = blocks.day_shape(DAY, [focus("23:00", 180, project="tl")]).blocks
        self.assertEqual(b.duration_sec, 3600)

    def test_the_day_is_clipped_in_the_zone_its_events_were_lived_in(self):
        # +03:00 events: midnight means local midnight, not UTC's.
        shape = blocks.day_shape(DAY, [ev(IDLE_END, "06:00", away_sec=36_000)])
        self.assertTrue(shape.blocks[0].start.endswith("00:00+03:00"),
                        shape.blocks[0].start)

    def test_an_unrecognized_date_leaves_the_fold_alone_rather_than_guessing(self):
        [b] = blocks.day_shape("whenever",
                               [ev(IDLE_END, "18:00", away_sec=90_000)]).blocks
        self.assertEqual(b.duration_sec, 90_000)

    def test_build_blocks_itself_stays_unclipped(self):
        [b] = blocks.build_blocks([ev(IDLE_END, "18:00", away_sec=90_000)])
        self.assertEqual(b.duration_sec, 90_000)


class Members(unittest.TestCase):
    """`fold` also hands back the events, because a page has to draw them."""

    def test_every_event_lands_in_a_block_or_in_excluded(self):
        # The invariant the Timeline rests on: folding summarizes, it never loses.
        evs = [
            focus("09:00", 30, project="tl"),
            ev(FILE_CHANGE, "09:05", project="tl", path="~/dev/tl/gate.py"),
            ev(FILE_CHANGE, "09:06", path="~/dev/tl/build/out.min.js"),
            focus("10:00", 20, process="MsMpEng.exe", anchor=""),
            ev(GIT_COMMIT, "nope"),
        ]
        f = blocks.fold(evs)
        seen = [e for g in f.groups for e in g.events] + list(f.excluded)
        self.assertEqual(len(seen), len(evs))
        self.assertEqual({id(e) for e in seen}, {id(e) for e in evs})

    def test_members_are_the_events_that_made_the_block(self):
        a = focus("09:00", 30, project="tl")
        b = ev(FILE_CHANGE, "09:05", project="tl", path="~/dev/tl/gate.py")
        [g] = blocks.fold([a, b]).groups
        self.assertEqual(list(g.events), [a, b])
        self.assertEqual(g.block.events, 2)

    def test_members_are_in_the_order_they_happened(self):
        late, early = focus("11:00", 5, project="tl"), focus("09:00", 5, project="tl")
        groups = blocks.fold([late, early]).groups
        self.assertEqual([g.events[0] for g in groups], [early, late])

    def test_excluded_holds_the_machine_and_the_build_output(self):
        av = focus("10:00", 20, process="MsMpEng.exe", anchor="")
        noise = ev(FILE_CHANGE, "09:06", path="~/dev/tl/node_modules/x/a.js")
        f = blocks.fold([focus("09:00", 5, project="tl"), av, noise])
        self.assertEqual({id(e) for e in f.excluded}, {id(av), id(noise)})

    def test_an_unparseable_timestamp_is_excluded_not_placed(self):
        bad = ev(GIT_COMMIT, "nope")
        f = blocks.fold([focus("09:00", 5, project="tl"), bad])
        self.assertIn(id(bad), {id(e) for e in f.excluded})

    def test_an_event_outside_the_day_is_excluded_not_clipped_to_its_edge(self):
        # Yesterday's commit filed into today would otherwise pile up at 00:00.
        stray = make_event(GIT_COMMIT, kind="git", adapter="test", payload={},
                           ts_wall="2026-08-07T23:00:00+03:00")
        f = blocks.day_fold(DAY, [focus("09:00", 5, project="tl"), stray])
        self.assertIn(id(stray), {id(e) for e in f.excluded})

    def test_blocks_is_the_same_shape_fold_and_build_blocks_agree(self):
        evs = [focus("09:00", 30, project="tl"), ev(IDLE_START, "12:00")]
        self.assertEqual(blocks.fold(evs).blocks, blocks.build_blocks(evs))

    def test_an_empty_stream_folds_to_nothing_rather_than_raising(self):
        f = blocks.fold([])
        self.assertEqual((f.groups, f.excluded, f.blocks), ((), (), []))


class LockScreen(unittest.TestCase):
    """The lock screen is absence wearing a foreground window (`sysproc.py`)."""

    def test_the_windows_lock_screen_is_not_work(self):
        lock = focus("09:00", 45, anchor="", process="LockApp.exe")
        self.assertIsNone(blocks.event_kind(lock))
        self.assertEqual(blocks.build_blocks([lock]), [])

    def test_its_hours_are_counted_as_the_machine_not_as_the_day(self):
        shape = blocks.day_shape(DAY, [
            focus("09:00", 30, project="tl"),
            focus("10:00", 45, anchor="", process="LockApp.exe"),
        ])
        self.assertEqual(shape.active_sec, 1800)
        self.assertEqual(shape.machine_sec, 45 * 60)


class Persistence(unittest.TestCase):
    def _shape(self):
        return blocks.day_shape(DAY, [
            focus("09:00", 60, project="tl", anchor="gate.py - VS Code"),
            ev(FILE_CHANGE, "09:10", project="tl", path="~/dev/tl/gate.py"),
            ev(IDLE_START, "12:00"),
            ev(IDLE_END, "13:00", away_sec=3600),
        ])

    def test_a_shape_round_trips_through_json(self):
        import json
        shape = self._shape()
        back = blocks.DayShape.from_dict(json.loads(json.dumps(shape.to_dict())))
        self.assertEqual(back, shape)

    def test_it_carries_no_title_no_path_no_anchor(self):
        import json
        text = json.dumps(self._shape().to_dict())
        for leak in ("gate.py", "VS Code", "~/dev", "anchor", "process", "path"):
            self.assertNotIn(leak, text, leak)

    def test_a_corrupt_stored_shape_reads_back_as_an_empty_one(self):
        self.assertEqual(blocks.DayShape.from_dict({}).blocks, ())
        self.assertEqual(
            blocks.DayShape.from_dict({"blocks": ["nope", 3, None]}).blocks, ())


if __name__ == "__main__":
    unittest.main()
