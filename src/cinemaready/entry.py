from argparse import ArgumentParser
from functools import lru_cache
import json
from pathlib import Path
from flask import Blueprint, Flask, current_app, request, render_template, jsonify
from werkzeug.exceptions import BadRequest, RequestEntityTooLarge, UnsupportedMediaType

from .pipeline import DISPLAY, MODULES, execute, open_fixture, preview
from .duty_bulletin import BulletinError, ShiftEngine, TrainingUnavailable
from .duty_bulletin.evidence import (bulletin_evidence, export_credential,
                                     version_evidence, void_evidence)

routes = Blueprint('cinemaready', __name__)
bulletin_routes = Blueprint('bulletin', __name__)
CACHE = lru_cache(maxsize=10)(preview)
ENGINE = ShiftEngine()


def bulletin_engine():
    return ENGINE


def failure(message, status=422, code='INVALID_BATCH'):
    return {'code':code, 'message':message},status


def seating(quantity, mode):
    if type(quantity) is not int or not 1 <= quantity <= 60:
        raise ValueError('复核额度限 1 至 60 的整数')
    if mode not in ('balanced','focus'):
        raise ValueError('派单模式不可用')
    return quantity,mode


@routes.route('/')
def home():
    return render_template('desk.html',display=DISPLAY,modules=MODULES)


@routes.route('/health')
def health():
    return dict(status='ok',service='cinemaready')


@routes.route('/api/cinemaready/overview')
def overview():
    return CACHE()


@routes.route('/api/cinemaready/sample-batch')
def sample_batch():
    fixture=open_fixture()
    return jsonify({'records':fixture['records'],'as_of':fixture.get('as_of',96)})


@routes.post('/api/cinemaready/run')
def run_case():
    try:
        request_data=request.get_json()
    except (BadRequest,UnsupportedMediaType):
        return failure('应采用 JSON 单据',400,'INVALID_JSON')
    if not isinstance(request_data,dict):
        return failure('请求体应为 JSON 对象')
    fields=set(request_data)
    if fields-{'capacity','strategy','records','as_of'}:
        return failure('包含不支持的字段')
    try:
        stock,method=seating(request_data.get('capacity',12),request_data.get('strategy','balanced'))
        if 'records' in fields:
            return execute(request_data['records'],stock,method,as_of=request_data.get('as_of',96))
        if 'as_of' in fields:
            raise ValueError('调整截止日时需一并提交单据')
        return CACHE(stock,method)
    except ValueError as invalid:
        return failure(str(invalid))


@routes.route('/api/cinemaready/stages/<stage>')
def phase(stage):
    known=dict((entry[0],i) for i,entry in enumerate(MODULES))
    if stage not in known:
        return failure('此处置阶段尚未登记',404,'UNKNOWN_STAGE')
    try:
        number=request.args.get('capacity','12')
        if not number.isascii() or not number.isdecimal() or len(number)>2:
            raise ValueError('复核额度写法不正确')
        result=CACHE(*seating(int(number),request.args.get('strategy','balanced')))
    except ValueError as invalid:
        return failure(str(invalid))
    return dict(result['sections'][known[stage]],run_id=result['run_id'])


def _bulletin_payload():
    try:
        body=request.get_json()
    except (BadRequest,UnsupportedMediaType):
        raise BulletinError('应采用 JSON 单据')
    if not isinstance(body,dict) or not isinstance(body.get('records'),list):
        raise BulletinError('请求体须包含 records 数组')
    if not 1<=len(body['records'])<=2500:
        raise BulletinError('需要 1 至 2500 份可识别单据')
    cutoff=body.get('cutoff_day', body.get('as_of', 96))
    if type(cutoff) is not int or cutoff not in range(1,3651):
        raise BulletinError('关窗工日须为 1 至 3650 的整数')
    capacity,mode=seating(body.get('capacity',12),body.get('strategy','balanced'))
    fault=body.get('training_fault')
    if fault is not None and not isinstance(fault,str):
        raise BulletinError('训练故障标记须为字符串')
    allow_suspension=bool(body.get('allow_suspension',False))
    return body['records'],cutoff,capacity,mode,fault,allow_suspension


@bulletin_routes.route('/api/cinemaready/bulletin/versions')
def bulletin_versions():
    engine=bulletin_engine()
    return jsonify({'versions':version_evidence(engine.registry),
                    'voids':void_evidence(engine.registry)})


@bulletin_routes.route('/api/cinemaready/bulletin/publish',methods=['POST'])
def bulletin_publish():
    engine=bulletin_engine()
    try:
        records,cutoff,capacity,mode,fault,allow_suspension=_bulletin_payload()
        bulletin,prepared=engine.publish(records,cutoff,capacity,mode,
                                         training_fault=fault,
                                         allow_suspension=allow_suspension)
    except TrainingUnavailable as error:
        return failure(str(error),409,'DISPATCH_SUSPENDED')
    except (BulletinError,ValueError) as error:
        return failure(str(error),422,'BULLETIN_REJECTED')
    return jsonify({'公报':bulletin_evidence(bulletin),
                    '晚到隔离':[] if prepared is None else [item.evidence() for item in prepared['late']],
                    '入站隔离':[] if prepared is None else [issue.evidence() for issue in prepared['issues']],
                    '当班票据':[ticket.record() for ticket in bulletin.tickets]})


@bulletin_routes.route('/api/cinemaready/bulletin/<bulletin_id>')
def bulletin_detail(bulletin_id):
    engine=bulletin_engine()
    try:
        bulletin=engine.registry.bulletin(bulletin_id)
    except BulletinError as error:
        return failure(str(error),404,'BULLETIN_NOT_FOUND')
    return jsonify(bulletin_evidence(bulletin))


@bulletin_routes.route('/api/cinemaready/bulletin/<bulletin_id>/replay',methods=['POST'])
def bulletin_replay(bulletin_id):
    engine=bulletin_engine()
    try:
        bulletin=engine.registry.bulletin(bulletin_id)
        body=request.get_json(silent=True)
        if not isinstance(body,dict) or not isinstance(body.get('records'),list):
            raise BulletinError('回放须提交 records 数组')
        reproduced,issues,late=engine.reproduce(bulletin,body['records'])
    except BulletinError as error:
        return failure(str(error),422,'REPLAY_MISMATCH')
    return jsonify({'公报编号':bulletin.bulletin_id,'生效版本':bulletin.version.version_id,
                    '复算一致':True,'票据数':len(reproduced),
                    '晚到隔离':[item.evidence() for item in late],
                    '入站隔离':[issue.evidence() for issue in issues if issue.source_row>=0]})


@bulletin_routes.route('/api/cinemaready/bulletin/<bulletin_id>/close',methods=['POST'])
def bulletin_close(bulletin_id):
    engine=bulletin_engine()
    try:
        body=request.get_json(silent=True) or {}
        closed_day=body.get('closed_day')
        if type(closed_day) is not int:
            raise BulletinError('关窗工日须为整数')
        sealed=engine.close_window(bulletin_id,closed_day)
    except BulletinError as error:
        return failure(str(error),422,'WINDOW_CLOSE_REJECTED')
    return jsonify(bulletin_evidence(sealed))


@bulletin_routes.route('/api/cinemaready/bulletin/<bulletin_id>/credential')
def bulletin_credential(bulletin_id):
    engine=bulletin_engine()
    try:
        bulletin=engine.registry.bulletin(bulletin_id)
    except BulletinError as error:
        return failure(str(error),404,'BULLETIN_NOT_FOUND')
    return jsonify(export_credential(bulletin,engine.registry))


@bulletin_routes.route('/api/cinemaready/bulletin/void',methods=['POST'])
def bulletin_void():
    engine=bulletin_engine()
    try:
        body=request.get_json(silent=True)
        if not isinstance(body,dict) or not isinstance(body.get('key'),str):
            raise BulletinError('作废声明须包含单号 key')
        if type(body.get('voided_day')) is not int or not isinstance(body.get('reason'),str) or not body['reason']:
            raise BulletinError('作废声明须包含整数工日和原因')
        tainted=engine.void_actual(body['key'],body['voided_day'],body['reason'])
    except BulletinError as error:
        return failure(str(error),422,'VOID_REJECTED')
    return jsonify({'作废单号':body['key'],'污染版本':list(tainted)})


def make_app():
    configured=Flask(__name__,static_folder='web/static',template_folder='web/templates')
    configured.config.update(MAX_CONTENT_LENGTH=1_500_000)
    configured.json.sort_keys=False
    configured.register_blueprint(routes)
    configured.register_blueprint(bulletin_routes)
    configured.register_error_handler(RequestEntityTooLarge,lambda _:failure('导入批次超过 1.5 MB',413,'PAYLOAD_TOO_LARGE'))
    return configured


app=make_app()


def main():
    parser=ArgumentParser(prog='cinemaready')
    commands=parser.add_subparsers(required=True,dest='operation')
    web=commands.add_parser('serve')
    web.add_argument('--port',type=int,default=8000)
    local=commands.add_parser('evaluate')
    local.add_argument('--capacity',type=int,default=12)
    local.add_argument('--strategy',choices=('balanced','focus'),default='balanced')
    local.add_argument('--input',type=Path)
    local.add_argument('--output',type=Path)
    duty=commands.add_parser('bulletin')
    duty_sub=duty.add_subparsers(required=True,dest='bulletin_action')
    publish=duty_sub.add_parser('publish')
    publish.add_argument('--input',type=Path,required=True)
    publish.add_argument('--capacity',type=int,default=12)
    publish.add_argument('--strategy',choices=('balanced','focus'),default='balanced')
    publish.add_argument('--cutoff-day',type=int,dest='cutoff_day')
    publish.add_argument('--training-fault',dest='training_fault')
    close=duty_sub.add_parser('close')
    close.add_argument('bulletin_id')
    close.add_argument('--closed-day',type=int,required=True,dest='closed_day')
    replay=duty_sub.add_parser('replay')
    replay.add_argument('bulletin_id')
    replay.add_argument('--input',type=Path,required=True)
    credential=duty_sub.add_parser('credential')
    credential.add_argument('bulletin_id')
    credential.add_argument('--output',type=Path)
    void=duty_sub.add_parser('void')
    void.add_argument('key')
    void.add_argument('--voided-day',type=int,required=True,dest='voided_day')
    void.add_argument('--reason',required=True)
    action=parser.parse_args()
    if action.operation=='serve':
        from waitress import serve
        CACHE()
        serve(app,listen=f'0.0.0.0:{action.port}',threads=4)
    elif action.operation=='bulletin':
        run_bulletin(action)
    else:
        try:
            limits=seating(action.capacity,action.strategy)
            if action.input is not None:
                batch=open_fixture(action.input)
                result=execute(batch['records'],*limits,as_of=batch.get('as_of',96))
            else:
                result=CACHE(*limits)
            text=json.dumps(result,ensure_ascii=False,allow_nan=False,indent=2)+'\n'
            if action.output is not None:
                action.output.write_text(text,encoding='utf-8')
            else:
                print(text,end='')
        except (ValueError,OSError) as failure:
            parser.error(str(failure))


def run_bulletin(action):
    engine=ENGINE
    try:
        if action.bulletin_action=='publish':
            batch=open_fixture(action.input)
            cutoff=action.cutoff_day if action.cutoff_day is not None else batch.get('as_of',96)
            bulletin,prepared=engine.publish(batch['records'],cutoff,action.capacity,
                                             action.strategy,training_fault=action.training_fault)
            payload={'公报':bulletin_evidence(bulletin),
                     '晚到隔离':[item.evidence() for item in prepared['late']],
                     '当班票据':[ticket.record() for ticket in bulletin.tickets]}
        elif action.bulletin_action=='close':
            payload=bulletin_evidence(engine.close_window(action.bulletin_id,action.closed_day))
        elif action.bulletin_action=='replay':
            batch=open_fixture(action.input)
            bulletin=engine.registry.bulletin(action.bulletin_id)
            _,_,late=engine.reproduce(bulletin,batch['records'])
            payload={'公报编号':bulletin.bulletin_id,'复算一致':True,
                     '晚到隔离':[item.evidence() for item in late]}
        elif action.bulletin_action=='credential':
            payload=export_credential(engine.registry.bulletin(action.bulletin_id),engine.registry)
        else:
            tainted=engine.void_actual(action.key,action.voided_day,action.reason)
            payload={'作废单号':action.key,'污染版本':list(tainted)}
        print(json.dumps(payload,ensure_ascii=False,allow_nan=False,indent=2))
    except (BulletinError,TrainingUnavailable,ValueError,OSError) as error:
        raise SystemExit(f'公报流程拒绝: {error}')


if __name__=='__main__':
    main()
