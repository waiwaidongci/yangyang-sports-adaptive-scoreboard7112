"""Regression tests for the segment holdout (赛段留出对照) repair.

Covers:
* 20% holdout ratio actually routes ~20% of a 1000-request segment to the
  control (baseline) board;
* a stable number (subject) never changes group across receipts, retries and
  publication epochs; grouping is persisted once;
* late feedback is read back under the original cohort;
* edition 2 retiring the control board keeps the old cohort sticky while the
  system applies the screen-vs-sample policy and reports affected viewers and
  cost;
* the whole-segment readback stays under two seconds at scale.
"""
import json
import time
import unittest
from copy import deepcopy

from service.domain import holdout, strategy, workflow
from service.scenario import load_steps, play
from tests import FIXTURE_DIRECTORY
from tests.test_operator import OperatorSetup


SCOPE = 'river-track'
SEGMENT = 'wheelchair-racing'
HOLDOUT_BP = 2000


class HoldoutSetup(OperatorSetup):
    def start(self):
        super().start()
        self.control_subjects = []

    def stage_holdout(self, bp=HOLDOUT_BP, name='holdout-first', fallback=None,
                      entries=None, baseline=None):
        stage = deepcopy(self.stage)
        stage['name'] = name
        stage['holdout_bp'] = bp
        stage['min_sample'] = 1
        stage['budget'] = 200
        if fallback is not None:
            stage['holdout_fallback'] = fallback
        if entries is not None:
            stage['entries'] = entries
        if baseline is not None:
            stage['baseline'] = baseline
        return self.invoke('stage-scoreboard-program', stage)

    def publish(self, edition=1, epoch=0, at=80):
        return self.invoke('activate-scoreboard-program',
                           {'edition': edition, 'epoch': epoch, 'at': at})

    def request_for(self, receipt, at=110, subject=None, **over):
        data = {**self.request, 'receipt': receipt, 'at': at}
        if subject is not None:
            data['subject'] = subject
        data.update(over)
        return data

    def bucket_for_subject(self, subject, scope=SCOPE):
        return strategy.stable_bucket(f'{scope}:{subject}')

    def find_control_subjects(self, count=12, pool=120, prefix='viewer'):
        found = []
        for i in range(pool):
            name = f'{prefix}-{i:03d}'
            if self.bucket_for_subject(name) < HOLDOUT_BP:
                found.append(name)
                if len(found) == count:
                    break
        return found

    def refresh_track_frame(self, at=165, sequence=2):
        frame = deepcopy(self.frames[1])
        frame.update({'sequence': sequence, 'at': at})
        self.invoke('observe', frame)

    def ledger_rows(self):
        with self.app.storage.connection() as db:
            return [dict(row) for row in db.execute(
                'SELECT identity,scope,segment,subject,bucket,cohort,control_item,edition,epoch '
                'FROM holdout_assignment ORDER BY identity')]

    def receipts_for(self, epoch=None, cohort=None):
        sql = 'SELECT receipt,identity,cohort,route,item,epoch,at FROM dispatch_receipt WHERE scope=?'
        args = [SCOPE]
        if epoch is not None:
            sql += ' AND epoch=?'
            args.append(epoch)
        if cohort is not None:
            sql += ' AND cohort=?'
            args.append(cohort)
        sql += ' ORDER BY seq'
        with self.app.storage.connection() as db:
            return [dict(row) for row in db.execute(sql, args)]


class DistributionTests(HoldoutSetup, unittest.TestCase):
    def setUp(self):
        self.start()
        self.stage_holdout()
        self.publish()
        self.feed()

    def test_twenty_percent_routes_about_a_fifth_to_control_board(self):
        # The reported incident: with holdout_bp=2000 every one of 1000 same
        # segment requests used the treatment board.
        control = treatment = 0
        for i in range(1000):
            out = self.invoke('choose-announcement-output',
                              self.request_for(f'seg-{i:04d}', at=110 + (i % 50)))
            self.assertIn(out['group'], ('control', 'treatment'))
            self.assertEqual(out['cohort'], out['group'])
            if out['group'] == 'control':
                control += 1
                self.assertLess(out['bucket'], HOLDOUT_BP)
                self.assertEqual(out['selected'], self.base)
                self.assertEqual(out['routing']['mode'], 'control_board')
            else:
                treatment += 1
                self.assertGreaterEqual(out['bucket'], HOLDOUT_BP)
        self.assertGreater(control, 0)
        self.assertAlmostEqual(control / 1000, 0.20, delta=0.06)
        self.assertGreater(treatment, 700)
        # Persisted receipts carry the original group for post-race readback.
        rows = self.receipts_for(epoch=1)
        self.assertEqual(len(rows), 1000)
        self.assertEqual(sum(1 for r in rows if r['cohort'] == 'control'), control)
        self.assertTrue(all(r['route'] == ('control_board' if r['cohort'] == 'control' else 'ranked')
                           for r in rows))
        # The segment readback by group agrees with the live decisions.
        report = self.invoke('read-holdout-summary',
                             {'scope': SCOPE, 'epoch': 1, 'at': 160})
        self.assertEqual(report['holdout_bp'], HOLDOUT_BP)
        self.assertEqual(report['groups']['control']['requests'], control)
        self.assertEqual(report['groups']['control']['exposed'], control)
        self.assertEqual(report['groups']['control']['items'][0]['key'], self.base)
        self.assertEqual(report['groups']['treatment']['requests'], treatment)
        summary = self.invoke('read-feedback-summary',
                              {'scope': SCOPE, 'epoch': 1, 'at': 160})
        self.assertEqual(summary['groups']['control']['requests'], control)

    def test_preview_can_demonstrate_either_bucket_without_persisting(self):
        data = {**self.preview_data(), 'holdout_bp': HOLDOUT_BP}
        control_preview = strategy.preview({**data, 'bucket': 0})
        self.assertEqual(control_preview['group'], 'control')
        self.assertEqual(control_preview['selected'], self.base)
        treatment_preview = strategy.preview({**data, 'bucket': 9999})
        self.assertEqual(treatment_preview['group'], 'treatment')
        self.assertEqual(treatment_preview['selected'], self.alternate)
        # Preview never writes assignments or receipts.
        self.assertEqual(self.ledger_rows(), [])


class StickyGroupTests(HoldoutSetup, unittest.TestCase):
    def setUp(self):
        self.start()
        self.stage_holdout()
        self.publish()
        self.feed()
        self.subject = self.find_control_subjects(count=1)[0]
        self.bucket = self.bucket_for_subject(self.subject)
        self.assertLess(self.bucket, HOLDOUT_BP)

    def test_same_number_repeat_and_retry_keep_group(self):
        first = self.invoke('choose-announcement-output',
                            self.request_for('stick-first', at=110, subject=self.subject))
        self.assertEqual(first['group'], 'control')
        self.assertEqual(first['bucket'], self.bucket)
        self.assertEqual(first['selected'], self.base)
        self.assertFalse(first['reused'])

        # Same receipt retry returns the stored decision and never regroups.
        retry = self.invoke('choose-announcement-output',
                            self.request_for('stick-first', at=110, subject=self.subject))
        self.assertTrue(retry['reused'])
        self.assertEqual((retry['group'], retry['bucket'], retry['selected']),
                         ('control', self.bucket, self.base))

        # A new receipt for the same number is the same cohort and bucket.
        again = self.invoke('choose-announcement-output',
                            self.request_for('stick-second', at=112, subject=self.subject))
        self.assertFalse(again['reused'])
        self.assertEqual((again['group'], again['bucket']), ('control', self.bucket))
        self.assertEqual(again['selected'], self.base)

        rows = [r for r in self.ledger_rows() if r['identity'] == f'{SCOPE}:{self.subject}']
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['cohort'], 'control')
        self.assertEqual(rows[0]['bucket'], self.bucket)
        self.assertEqual(rows[0]['control_item'], self.base)

    def test_publishing_a_new_version_does_not_regroup(self):
        first = self.invoke('choose-announcement-output',
                            self.request_for('cross-v1', at=110, subject=self.subject))
        self.assertEqual(first['group'], 'control')

        # Second edition keeps the same experiment ratio and boards.
        self.stage_holdout(name='holdout-second')
        self.publish(edition=2, epoch=1, at=170)
        self.refresh_track_frame(at=165)

        second = self.invoke('choose-announcement-output',
                             self.request_for('cross-v2', at=175, subject=self.subject))
        self.assertEqual(second['epoch'], 2)
        self.assertEqual(second['group'], 'control')
        self.assertEqual(second['bucket'], self.bucket)
        self.assertEqual(second['assignment']['control_item'], self.base)
        # The old control board is still listed in v2 and serves the cohort.
        self.assertEqual(second['selected'], self.base)
        self.assertEqual(second['routing']['mode'], 'control_board')

        rows = [r for r in self.ledger_rows() if r['identity'] == f'{SCOPE}:{self.subject}']
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['edition'], 1)
        self.assertEqual(rows[0]['epoch'], 1)

        review = self.invoke('read-decision-receipt', {'receipt': 'cross-v2'})
        self.assertEqual(review['receipt']['group'], 'control')


class LateFeedbackGroupTests(HoldoutSetup, unittest.TestCase):
    def setUp(self):
        self.start()
        self.stage_holdout()
        self.publish()
        self.feed()
        self.subject = self.find_control_subjects(count=1)[0]
        self.decision = self.invoke(
            'choose-announcement-output',
            self.request_for('late-receipt', at=110, subject=self.subject))
        self.assertEqual(self.decision['group'], 'control')

    def test_late_feedback_is_attributed_to_original_group(self):
        result = self.invoke('record-announcement-result', {
            'receipt': 'late-receipt', 'event': 'late-event-1',
            'at': 112, 'received': 250, 'label': strategy.LABELS[0]})
        self.assertTrue(result['recorded'])
        self.assertEqual(result['group'], 'control')
        self.assertEqual(result['item'], self.base)

        timeline = self.invoke('read-feedback-timeline', {'receipt': 'late-receipt'})['timeline']
        self.assertEqual(timeline['group'], 'control')
        self.assertEqual(timeline['label'], strategy.LABELS[0])

        samples = self.invoke('sample-outcomes', {'scope': SCOPE, 'epoch': 1, 'at': 250})
        self.assertEqual(len(samples['items']), 1)
        self.assertEqual(samples['items'][0]['group'], 'control')
        self.assertEqual(samples['items'][0]['state'], 'labeled')

        summary = self.invoke('read-feedback-summary',
                              {'scope': SCOPE, 'epoch': 1, 'at': 250})
        control = summary['groups']['control']
        self.assertEqual(control['counts'][strategy.LABELS[0]], 1)
        self.assertEqual(control['labeled'], 1)

        report = self.invoke('read-holdout-summary',
                              {'scope': SCOPE, 'epoch': 1, 'at': 250})
        self.assertEqual(report['groups']['control']['counts'][strategy.LABELS[0]], 1)
        self.assertEqual(report['groups']['control']['good_rate'], 1.0)
        comparison = report['comparison']
        self.assertEqual(comparison['control']['labeled'], 1)
        self.assertEqual(comparison['control']['good_rate'], 1.0)
        # The treatment cohort has no labels yet, so no verdict is ready.
        self.assertIsNone(comparison['better_group'])
        self.assertFalse(comparison['readback_ready'])

    def test_group_comparison_verdicts_the_better_cohort_once_samples_exist(self):
        # Control (aux board) reads well ...
        self.invoke('record-announcement-result', {
            'receipt': 'late-receipt', 'event': 'control-good',
            'at': 112, 'received': 114, 'label': strategy.LABELS[0]})
        # ... while a treatment audience on the new board reports delayed read.
        treatment_subject = 'audience-001'
        self.assertGreaterEqual(self.bucket_for_subject(treatment_subject), HOLDOUT_BP)
        treat = self.invoke('choose-announcement-output',
                            self.request_for('treat-receipt', at=110, subject=treatment_subject))
        self.assertEqual(treat['group'], 'treatment')
        self.assertEqual(treat['selected'], self.alternate)
        self.invoke('record-announcement-result', {
            'receipt': 'treat-receipt', 'event': 'treatment-bad',
            'at': 112, 'received': 114, 'label': strategy.LABELS[1]})

        report = self.invoke('read-holdout-summary',
                             {'scope': SCOPE, 'epoch': 1, 'at': 115})
        comparison = report['comparison']
        self.assertTrue(comparison['readback_ready'])
        self.assertEqual(comparison['better_group'], 'control')
        self.assertEqual(comparison['delta_control_minus_treatment'], 1.0)
        self.assertEqual(comparison['control']['good_rate'], 1.0)
        self.assertEqual(comparison['treatment']['good_rate'], 0.0)


class RetiredControlBoardTests(HoldoutSetup, unittest.TestCase):
    """Edition 2 removes the control board; the cohort is frozen, the system
    chooses the fallback policy and reports affected viewers plus cost."""

    def setup_retirement(self, fallback):
        self.start()
        self.stage_holdout()
        self.publish()
        self.feed()
        self.subjects = self.find_control_subjects(count=16, pool=160)
        self.assertGreaterEqual(len(self.subjects), 8)
        for index, subject in enumerate(self.subjects):
            out = self.invoke('choose-announcement-output',
                               self.request_for(f'v1-{index:03d}', at=110, subject=subject))
            self.assertEqual(out['group'], 'control')
            self.assertEqual(out['selected'], self.base)

        # Edition 2 drops aux-board from the programme and makes track-board
        # the baseline; the retired control board cannot be selected anymore.
        track_entry = deepcopy(self.stage['entries'][1])
        third_entry = {
            'key': 'third-board', 'label': 'third board unit',
            'channels': ['lap'], 'height': 80, 'caption_columns': 90,
            'audio': True, 'manual': False, 'static_brightness': 2100,
        }
        self.stage_holdout(name='control-retired-v2', bp=0, fallback=fallback,
                           entries=[track_entry, third_entry], baseline=self.alternate)
        self.publish(edition=2, epoch=1, at=170)
        self.refresh_track_frame(at=165)

        self.v2_outputs = []
        for index, subject in enumerate(self.subjects):
            out = self.invoke('choose-announcement-output',
                             self.request_for(f'v2-{index:03d}', at=175, subject=subject))
            self.v2_outputs.append(out)
        return self.subjects

    def test_screen_policy_preserves_picture_and_reports_crossing_cost(self):
        subjects = self.setup_retirement(strategy.FALLBACK_SCREEN)
        for out in self.v2_outputs:
            self.assertEqual(out['epoch'], 2)
            # The group never switches ...
            self.assertEqual(out['group'], 'control')
            # ... and the retired old board is no longer served.
            self.assertNotEqual(out['selected'], self.base)
            self.assertEqual(out['selected'], self.alternate)
            self.assertEqual(out['routing']['mode'], 'screen_fallback')
            self.assertTrue(out['routing']['crossed'])
            self.assertEqual(out['routing']['target'], self.base)

        report = self.invoke('read-holdout-summary',
                             {'scope': SCOPE, 'epoch': 2, 'at': 180})
        impact = report['impact']
        self.assertEqual(impact['policy'], 'screen')
        self.assertEqual(impact['affected_viewers'], len(subjects))
        self.assertEqual(impact['rerouted_viewers'], len(subjects))
        self.assertEqual(impact['withheld_viewers'], 0)
        self.assertEqual(impact['cost']['applied'], 'screen')
        self.assertEqual(impact['cost']['screen_crossed_viewers'], len(subjects))
        self.assertEqual(impact['cost']['lost_impressions'], 0)
        affected_ids = {viewer['identity'] for viewer in impact['viewers']}
        for subject in subjects:
            self.assertIn(f'{SCOPE}:{subject}', affected_ids)
        boards = {board['key']: board for board in impact['control_boards']}
        self.assertIn(self.base, boards)
        self.assertFalse(boards[self.base]['in_active_edition'])
        self.assertEqual(boards[self.base]['source_state'], 'stale')
        # Cohort readback still files the rerouted exposures under control.
        control = report['groups']['control']
        self.assertEqual(control['requests'], len(subjects))
        self.assertEqual(control['exposed'], len(subjects))
        self.assertEqual(control['items'][0]['key'], self.alternate)

        impact_only = self.invoke('read-holdout-impact', {'scope': SCOPE, 'at': 180})
        self.assertEqual(impact_only['impact']['affected_viewers'], len(subjects))
        # The ledger keeps the original cohort and original control board.
        for subject in subjects[:3]:
            row = next(r for r in self.ledger_rows() if r['identity'] == f'{SCOPE}:{subject}')
            self.assertEqual((row['cohort'], row['control_item']), ('control', self.base))

    def test_sample_policy_preserves_cohort_and_reports_lost_picture_cost(self):
        subjects = self.setup_retirement(strategy.FALLBACK_SAMPLE)
        for out in self.v2_outputs:
            self.assertEqual(out['group'], 'control')
            self.assertIsNone(out['selected'])
            self.assertEqual(out['routing']['mode'], 'control_withheld')
            self.assertFalse(out['routing']['crossed'])

        report = self.invoke('read-holdout-report',
                              {'scope': SCOPE, 'epoch': 2, 'at': 180})
        impact = report['impact']
        self.assertEqual(impact['policy'], 'sample')
        self.assertEqual(impact['affected_viewers'], len(subjects))
        self.assertEqual(impact['withheld_viewers'], len(subjects))
        self.assertEqual(impact['rerouted_viewers'], 0)
        self.assertEqual(impact['cost']['applied'], 'sample')
        self.assertEqual(impact['cost']['sample_withheld_viewers'], len(subjects))
        self.assertEqual(impact['cost']['lost_impressions'], len(subjects))
        control = report['groups']['control']
        self.assertEqual(control['requests'], len(subjects))
        self.assertEqual(control['exposed'], 0)
        self.assertEqual(control['unexposed'], len(subjects))
        # Withheld exposures have no receipt item, so no feedback can attach:
        # the control sample is not contaminated by the new board.
        with self.assertRaises(Exception):
            self.invoke('record-announcement-result', {
                'receipt': 'v2-000', 'event': 'should-not-attach',
                'at': 177, 'received': 178, 'label': strategy.LABELS[0]})


class ReadbackPerformanceTests(HoldoutSetup, unittest.TestCase):
    def setUp(self):
        self.start()
        self.stage_holdout()
        self.publish()
        self.N = 20_000
        labels = strategy.LABELS
        with self.app.storage.connection() as db:
            with self.app.storage.transaction(db):
                for i in range(self.N):
                    cohort = 'control' if i % 5 == 0 else 'treatment'
                    item = self.base if cohort == 'control' else self.alternate
                    route = 'control_board' if cohort == 'control' else 'ranked'
                    receipt = f'bulk-{i:06d}'
                    db.execute('''INSERT INTO dispatch_receipt
                        (seq,receipt,scope,segment,epoch,at,item,request_hash,result,identity,cohort,route)
                        VALUES(?,?,?,?,?,?,?,?,?,?,?,?)''',
                        (i + 1, receipt, SCOPE, SEGMENT, 1, 100 + (i % 400), item,
                         f'hash-{i}', json.dumps({'selected': item}), f'bulk-key-{i}',
                         cohort, route))
                    if i % 2 == 0:
                        label = labels[0] if i % 3 else labels[1]
                        db.execute('''INSERT INTO outcome(event,receipt,label,at,received)
                            VALUES(?,?,?,?,?)''',
                            (f'ev-{i}', receipt, label, 105 + (i % 300), 110 + (i % 300)))

    def test_whole_segment_readback_under_two_seconds(self):
        started = time.perf_counter()
        report = self.invoke('read-holdout-summary',
                             {'scope': SCOPE, 'epoch': 1, 'at': 499})
        elapsed = time.perf_counter() - started
        self.assertLess(elapsed, 2.0, f'readback took {elapsed:.3f}s')
        self.assertEqual(report['groups']['control']['requests'], self.N // 5)
        self.assertEqual(report['groups']['treatment']['requests'], self.N - self.N // 5)
        self.assertGreater(report['groups']['control']['labeled'], 0)

        started = time.perf_counter()
        summary = self.invoke('read-feedback-summary',
                              {'scope': SCOPE, 'epoch': 1, 'at': 499})
        summary_elapsed = time.perf_counter() - started
        self.assertLess(summary_elapsed, 2.0, f'summary took {summary_elapsed:.3f}s')
        self.assertEqual(sum(t['labeled'] for t in summary['totals']), self.N // 2)


class ModuleSurfaceTests(unittest.TestCase):
    def test_holdout_module_exposes_core_helpers(self):
        self.assertEqual(strategy.cohort_of_bucket(1999, 2000), strategy.COHORT_CONTROL)
        self.assertEqual(strategy.cohort_of_bucket(2000, 2000), strategy.COHORT_TREATMENT)
        self.assertEqual(strategy.cohort_of_bucket(0, 0), strategy.COHORT_TREATMENT)
        self.assertEqual(strategy.cohort_of_bucket(9999, 10000), strategy.COHORT_CONTROL)
        bucket = strategy.stable_bucket('river-track:viewer-1')
        self.assertIsInstance(bucket, int)
        self.assertTrue(0 <= bucket < 10_000)
        self.assertEqual(strategy.stable_bucket('river-track:viewer-1'), bucket)
        self.assertTrue(callable(holdout.report))
        self.assertIn('read-holdout-summary', workflow.ACTIONS)
        self.assertIn('read-holdout-impact', workflow.ACTIONS)

    def test_fallback_policy_aliases_and_default(self):
        self.assertEqual(strategy.settings({'holdout_bp': 2000})['holdout_fallback'], 'screen')
        self.assertEqual(strategy.settings({'holdout_fallback': 'sample'})['holdout_fallback'], 'sample')
        self.assertEqual(strategy.settings({'holdout_mode': '保样本'})['holdout_fallback'], 'sample')
        self.assertEqual(strategy.settings({'protect_sample': True})['holdout_fallback'], 'sample')
        self.assertEqual(strategy.settings({'preserve_screen': True})['holdout_fallback'], 'screen')
        with self.assertRaises(ValueError):
            strategy.settings({'holdout_fallback': 'explode'})


class DisabledControlBoardTests(HoldoutSetup, unittest.TestCase):
    """Retirement via controller disable (board still listed in edition 2)."""

    def setUp(self):
        self.start()
        self.stage_holdout()
        self.publish()
        self.feed()
        self.subject = 'fan-01'
        self.assertEqual(self.bucket_for_subject(self.subject), 1995)
        first = self.invoke('choose-announcement-output',
                            self.request_for('disable-v1', at=110, subject=self.subject))
        self.assertEqual((first['group'], first['selected']), ('control', self.base))

    def test_disabled_control_controller_triggers_screen_fallback(self):
        # Edition 2 keeps the programme list but the control controller is
        # switched off after the race segment.
        self.stage_holdout(name='control-disable-v2', bp=0, fallback=strategy.FALLBACK_SCREEN)
        self.publish(edition=2, epoch=1, at=170)
        self.refresh_track_frame(at=165)
        self.invoke('bind-display-controller', {
            'scope': SCOPE, 'key': self.base, 'expected_generation': 1,
            'enabled': False, 'at': 171})

        out = self.invoke('choose-announcement-output',
                          self.request_for('disable-v2', at=175, subject=self.subject))
        self.assertEqual(out['group'], 'control')
        self.assertEqual(out['bucket'], 1995)
        self.assertEqual(out['selected'], self.alternate)
        self.assertEqual(out['routing']['mode'], 'screen_fallback')

        report = self.invoke('read-holdout-summary', {'scope': SCOPE, 'epoch': 2, 'at': 180})
        impact = report['impact']
        self.assertEqual(impact['affected_viewers'], 1)
        self.assertEqual(impact['rerouted_viewers'], 1)
        board = next(b for b in impact['control_boards'] if b['key'] == self.base)
        self.assertEqual(board['source_state'], 'disabled')
        self.assertTrue(board['in_active_edition'])


class HoldoutScenarioTests(HoldoutSetup, unittest.TestCase):
    def setUp(self):
        self.start()

    def test_holdout_demo_fixture_plays_end_to_end(self):
        steps = load_steps(FIXTURE_DIRECTORY / 'holdout-demo.json')
        outcome = play(self.app, steps)
        self.assertEqual(outcome['passed'], len(steps))
        impact_step = outcome['steps'][-1]['result']['impact']
        self.assertEqual(impact_step['affected_viewers'], 1)
        self.assertEqual(impact_step['rerouted_viewers'], 1)
        self.assertEqual(impact_step['viewers'][0]['identity'], f'{SCOPE}:fan-01')
        self.assertEqual(impact_step['viewers'][0]['route'], 'screen_fallback')


if __name__ == '__main__':
    unittest.main()
