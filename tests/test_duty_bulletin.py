import pytest

from cinemaready.pipeline import open_fixture
from cinemaready.duty_bulletin import (BulletinError, ShiftEngine, TrainingUnavailable,
                                       VersionRegistry, VoidNotice)
from cinemaready.duty_bulletin.contracts import BulletinTicket, ShiftBulletin, TrainingBundle
from cinemaready.duty_bulletin.service import intake_with_cutoff


@pytest.fixture
def sample():
    doc = open_fixture()
    return doc['records'], doc['as_of']


@pytest.fixture
def engine():
    return ShiftEngine()


def publish(engine, records, cutoff=96, **kwargs):
    bulletin, _ = engine.publish(records, cutoff, 12, 'balanced', **kwargs)
    return bulletin


def test_publish_registers_version_and_tickets(engine, sample):
    records, cutoff = sample
    bulletin = publish(engine, records, cutoff)
    assert not bulletin.suspended and len(bulletin.tickets) == 22
    assert bulletin.version.calibration_parameters
    assert engine.registry.latest_active().bundle.version_id == bulletin.version.version_id
    # 版本三件套指纹互相绑定
    lineage = bulletin.version.lineage()
    assert lineage['feature_fingerprint'] and lineage['model_fingerprint'] and lineage['calibration_digest']


def test_replay_is_reproducible_after_late_revision(engine, sample):
    records, cutoff = sample
    bulletin = publish(engine, records, cutoff)
    target = bulletin.accepted_keys[0]
    original = next(row for row in records if row['key'] == target)
    late_records = records + [{**original, 'revision': original['revision'] + 8, 'received': cutoff + 5}]

    reproduced, _, late = engine.reproduce(bulletin, late_records)
    assert len(late) == 2  # 样例自带一条晚到单 + 新增改单
    stored = {(t.key, t.state, t.estimate, t.lower, t.upper) for t in bulletin.tickets}
    assert {(t.key, t.state, t.estimate, t.lower, t.upper) for t in reproduced} == stored


def test_late_records_never_enter_accepted_set(sample):
    records, cutoff = sample
    entries, _, late, total = intake_with_cutoff(records, cutoff)
    assert total == len(records)
    assert late and all(item.received > cutoff and item.code == 'AFTER_CUTOFF' for item in late)
    accepted = {row.key for row in entries}
    assert all(item.key not in accepted or item.received > cutoff for item in late)
    # 关窗日再放宽也不会让晚到单提前入站
    earlier_entries, _, earlier_late, _ = intake_with_cutoff(records, cutoff - 10)
    assert len(earlier_late) >= len(late)
    assert len(earlier_entries) <= len(entries)


def test_closed_bulletin_is_immutable(engine, sample):
    records, cutoff = sample
    bulletin = publish(engine, records, cutoff)
    sealed = engine.close_window(bulletin.bulletin_id, cutoff + 8)
    assert sealed.closed and sealed.tickets == bulletin.tickets
    with pytest.raises(BulletinError, match='已关窗'):
        engine.close_window(bulletin.bulletin_id, cutoff + 9)
    other = engine.publish(records, cutoff + 12, 12, 'balanced')[0]
    with pytest.raises(BulletinError, match='早于'):
        engine.close_window(other.bulletin_id, cutoff - 1)


def test_voided_training_actual_poisons_versions_but_not_new_retrain(engine, sample):
    records, cutoff = sample
    first = publish(engine, records, cutoff)
    train_key = first.version.training_keys[0]
    tainted = engine.void_actual(train_key, cutoff + 1, '实测传感器故障')
    assert tainted == (first.version.version_id,)
    assert engine.registry.is_polluted(first.version.version_id)

    second = publish(engine, records, cutoff + 4)
    assert second.version.version_id != first.version.version_id
    assert train_key not in second.version.training_keys
    assert not engine.registry.is_polluted(second.version.version_id)
    assert not engine.registry.get(first.version.version_id).active
    # 污染版本不得再签发
    from dataclasses import replace
    with pytest.raises(BulletinError, match='污染'):
        engine.registry.publish(replace(first, bulletin_id='forbidden-reuse'))


def test_retrain_failure_falls_back_to_clean_old_version(engine, sample):
    records, cutoff = sample
    first = publish(engine, records, cutoff)
    second = publish(engine, records, cutoff + 4, training_fault='训练节点不可用')
    assert second.version.version_id == first.version.version_id
    assert second.retrain_error == '训练节点不可用'
    assert second.fallback_versions == (first.version.version_id,)
    assert not second.suspended and second.tickets
    # 回退班次同样可复算
    reproduced, _, _ = engine.reproduce(second, records)
    assert {(t.key, t.estimate) for t in reproduced} == {(t.key, t.estimate) for t in second.tickets}


def test_fallback_skips_polluted_versions(engine, sample):
    records, cutoff = sample
    first = publish(engine, records, cutoff)
    engine.void_actual(first.version.training_keys[0], cutoff + 1, '坏数据')
    second = publish(engine, records, cutoff + 4)  # 干净新版
    third = publish(engine, records, cutoff + 8, training_fault='boom')
    assert third.version.version_id == second.version.version_id
    assert first.version.version_id not in third.fallback_versions
    assert second.version.version_id in third.fallback_versions


def test_no_clean_version_suspends_dispatch(sample):
    records, cutoff = sample
    empty = ShiftEngine()
    with pytest.raises(TrainingUnavailable):
        empty.publish(records, cutoff, 12, 'balanced', training_fault='boom')
    no_retrain = ShiftEngine()
    with pytest.raises(TrainingUnavailable):
        no_retrain.publish(records, cutoff, 12, 'balanced', retrain=False)
    # 暂停语义：唯一旧版被污染时也暂停
    engine = ShiftEngine()
    first = publish(engine, records, cutoff)
    engine.void_actual(first.version.training_keys[0], cutoff + 1, '坏数据')
    with pytest.raises(TrainingUnavailable):
        engine.publish(records, cutoff + 4, 12, 'balanced', training_fault='boom')


def test_suspended_bulletin_is_sealed_without_tickets_or_version(sample):
    from cinemaready.duty_bulletin.evidence import export_credential
    records, cutoff = sample
    engine = ShiftEngine()
    bulletin, prepared = engine.publish(records, cutoff, 12, 'balanced',
                                        training_fault='boom', allow_suspension=True)
    assert prepared is None and bulletin.suspended
    assert bulletin.tickets == () and bulletin.version is None
    assert bulletin.effective_version_id == 'SUSPENDED-NO-QUALIFIED-VERSION'
    assert bulletin.suspension_reason and bulletin.retrain_error
    credential = export_credential(bulletin, engine.registry)
    assert credential['公报']['暂停分派'] is True
    assert credential['版本溯源'] is None and credential['当班票据'] == []
    with pytest.raises(BulletinError, match='无可复算'):
        engine.reproduce(bulletin, records)
    # 暂停公报同样可关窗且不可重复关
    sealed = engine.close_window(bulletin.bulletin_id, cutoff + 5)
    assert sealed.closed and sealed.suspended


def test_feature_model_calibration_switch_atomically(engine, sample):
    records, cutoff = sample
    bulletin = publish(engine, records, cutoff)
    bundle = bulletin.version
    # 旧版指纹与当前数据不兼容时，禁止只换特征继续套用旧校准
    from cinemaready.duty_bulletin.service import score_live_bundle
    entries, _, _, _ = intake_with_cutoff([r for r in records if r['day'] >= 20], cutoff)
    with pytest.raises(BulletinError, match='不兼容'):
        score_live_bundle(bundle, entries, cutoff)


def test_bundle_rejects_missing_calibration_or_thin_training():
    kwargs = dict(feature_fingerprint='f' * 16, model_name='m', model_fingerprint='g' * 16,
                  calibration_method='x', calibration_parameters=(1.0, 2.0), calibration_size=3,
                  training_keys=tuple(f'K{i}' for i in range(16)), train_digest='t' * 16,
                  calibration_digest='c' * 16, replay_status='READY', replay_count=5, replay_mae=1.0)
    assert TrainingBundle(**kwargs).version_id
    with pytest.raises(BulletinError, match='校准区间缺失'):
        TrainingBundle(**{**kwargs, 'calibration_parameters': ()})
    with pytest.raises(BulletinError, match='训练实绩少于'):
        TrainingBundle(**{**kwargs, 'training_keys': tuple('K', )})
    with pytest.raises(BulletinError, match='回放'):
        TrainingBundle(**{**kwargs, 'replay_status': 'NO_MATURE_RESULT'})


def test_suspended_bulletin_carries_no_tickets():
    kwargs = dict(bulletin_id='b', shift_day=96, cutoff_day=96, published_day=96,
                  version=None, data_fingerprint='d', policy_fingerprint='p',
                  accepted_keys=('A',), accepted_revision=(('A', 1),),
                  tickets=(), capacity=12, mode='balanced',
                  suspended=True, suspension_reason='停')
    suspended = ShiftBulletin(**kwargs)
    assert suspended.effective_version_id == 'SUSPENDED-NO-QUALIFIED-VERSION'
    # 暂停公报绑定票据或版本都被拒绝
    with pytest.raises(BulletinError):
        ShiftBulletin(**{**kwargs, 'tickets': (BulletinTicket('A', 'z', '观察', 1.0, None, None, 1, 'X'),)})
    with pytest.raises(BulletinError):
        ShiftBulletin(**{**kwargs, 'version': _dummy_bundle()})
    # 非暂停公报缺版本或缺票据也被拒绝
    with pytest.raises(BulletinError):
        ShiftBulletin(**{**kwargs, 'suspended': False, 'suspension_reason': None})


def _dummy_bundle():
    return TrainingBundle(feature_fingerprint='f' * 16, model_name='m', model_fingerprint='g' * 16,
                          calibration_method='x', calibration_parameters=(1.0, 2.0), calibration_size=3,
                          training_keys=tuple(f'K{i}' for i in range(16)), train_digest='t' * 16,
                          calibration_digest='c' * 16, replay_status='READY', replay_count=5, replay_mae=1.0)


def test_void_notice_requires_complete_fields():
    VoidNotice('K', 10, '原因')
    with pytest.raises(BulletinError):
        VoidNotice('', 10, '原因')
    with pytest.raises(BulletinError):
        VoidNotice('K', 10, '')


def test_publish_is_deterministic_and_order_independent(engine, sample):
    records, cutoff = sample
    first = publish(engine, records, cutoff)
    second = publish(ShiftEngine(), list(reversed(records)), cutoff)
    assert first.bulletin_id == second.bulletin_id
    assert first.tickets == second.tickets


def test_credential_reconciles_version_and_accepted_actuals(engine, sample):
    from cinemaready.duty_bulletin.evidence import export_credential
    records, cutoff = sample
    bulletin = publish(engine, records, cutoff)
    credential = export_credential(bulletin, engine.registry)
    assert credential['公报']['生效版本'] == bulletin.version.version_id
    assert {row['单号'] for row in credential['采信实绩']} == set(bulletin.accepted_keys)
    assert len(credential['当班票据']) == len(bulletin.tickets)
    assert credential['版本溯源']['calibration_digest'] == bulletin.version.calibration_digest
    # 票据只引用采信单据
    assert {t.key for t in bulletin.tickets} <= set(bulletin.accepted_keys)
