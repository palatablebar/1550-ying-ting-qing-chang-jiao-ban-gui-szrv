import pytest

from cinemaready.entry import app, ENGINE
from cinemaready.pipeline import open_fixture

ROUTE = '/api/cinemaready/bulletin'


@pytest.fixture(autouse=True)
def clean_registry():
    registry = ENGINE.registry
    registry._versions.clear()
    registry._bulletins.clear()
    registry._voids.clear()
    registry._pollution.clear()
    yield
    registry._versions.clear()
    registry._bulletins.clear()
    registry._voids.clear()
    registry._pollution.clear()


@pytest.fixture
def document():
    doc = open_fixture()
    return doc


def test_publish_returns_reconcilable_credential(document):
    client = app.test_client()
    response = client.post(ROUTE + '/publish',
                           json={'records': document['records'], 'cutoff_day': document['as_of']})
    assert response.status_code == 200
    payload = response.get_json()
    bulletin_id = payload['公报']['公报编号']
    assert payload['公报']['生效版本'] and len(payload['当班票据']) == 22
    assert payload['晚到隔离']  # 样例自带晚到单

    credential = client.get(f'{ROUTE}/{bulletin_id}/credential').get_json()
    assert credential['公报']['生效版本'] == payload['公报']['生效版本']
    assert len(credential['当班票据']) == len(payload['当班票据'])
    assert credential['版本溯源']['feature_fingerprint'] == credential['公报']['特征指纹']
    assert credential['版本溯源']['calibration_digest'] == credential['公报']['校准区间指纹']


def test_replay_accepts_late_revision_but_keeps_tickets(document):
    client = app.test_client()
    published = client.post(ROUTE + '/publish',
                            json={'records': document['records'], 'cutoff_day': 96}).get_json()
    bulletin_id = published['公报']['公报编号']
    target = client.get(f'{ROUTE}/{bulletin_id}/credential').get_json()['采信实绩'][0]['单号']
    original = next(row for row in document['records'] if row['key'] == target)
    late_batch = document['records'] + [{**original, 'revision': 9, 'received': 105}]
    replay = client.post(f'{ROUTE}/{bulletin_id}/replay', json={'records': late_batch})
    assert replay.status_code == 200 and replay.get_json()['复算一致']
    assert any(item['单号'] == target for item in replay.get_json()['晚到隔离'])


def test_close_window_is_one_way(document):
    client = app.test_client()
    bulletin_id = client.post(ROUTE + '/publish',
                              json={'records': document['records'], 'cutoff_day': 96}).get_json()['公报']['公报编号']
    closed = client.post(f'{ROUTE}/{bulletin_id}/close', json={'closed_day': 104})
    assert closed.status_code == 200 and closed.get_json()['关窗状态'] == '已关窗'
    assert client.post(f'{ROUTE}/{bulletin_id}/close', json={'closed_day': 110}).status_code == 422


def test_void_then_suspension_and_retrain_paths(document):
    client = app.test_client()
    published = client.post(ROUTE + '/publish',
                            json={'records': document['records'], 'cutoff_day': 96}).get_json()
    bulletin_id = published['公报']['公报编号']
    train_key = ENGINE.registry.bulletin(bulletin_id).version.training_keys[0]
    voided = client.post(ROUTE + '/void',
                         json={'key': train_key, 'voided_day': 97, 'reason': '传感器故障'})
    assert voided.status_code == 200 and voided.get_json()['污染版本']

    suspended = client.post(ROUTE + '/publish',
                            json={'records': document['records'], 'cutoff_day': 100,
                                  'training_fault': 'boom'})
    assert suspended.status_code == 409
    assert suspended.get_json()['code'] == 'DISPATCH_SUSPENDED'

    # 显式接收暂停时，落一份无票据、无生效版本的暂停公报
    sealed = client.post(ROUTE + '/publish',
                         json={'records': document['records'], 'cutoff_day': 100,
                               'training_fault': 'boom', 'allow_suspension': True})
    assert sealed.status_code == 200
    body = sealed.get_json()
    assert body['公报']['暂停分派'] is True
    assert body['公报']['生效版本'] == 'SUSPENDED-NO-QUALIFIED-VERSION'
    assert body['当班票据'] == []
    suspended_id = body['公报']['公报编号']
    assert client.post(f'{ROUTE}/{suspended_id}/replay',
                       json={'records': document['records']}).status_code == 422

    retrained = client.post(ROUTE + '/publish',
                            json={'records': document['records'], 'cutoff_day': 100})
    assert retrained.status_code == 200
    assert retrained.get_json()['公报']['生效版本'] != published['公报']['生效版本']


def test_bulletin_validation_errors(document):
    client = app.test_client()
    assert client.post(ROUTE + '/publish', json={'records': []}).status_code == 422
    assert client.post(ROUTE + '/publish', json={}).status_code == 422
    assert client.post(ROUTE + '/publish',
                       json={'records': document['records'], 'cutoff_day': 0}).status_code == 422
    assert client.get(ROUTE + '/missing').status_code == 404
    assert client.post(ROUTE + '/void', json={'key': 'X'}).status_code == 422
