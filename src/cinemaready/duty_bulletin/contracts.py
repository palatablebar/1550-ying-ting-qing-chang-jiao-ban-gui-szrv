from dataclasses import dataclass, field

BULLETIN_POLICY_VERSION = 'cinemaready.bulletin.20261126.v1'
MIN_TRAINING_ROWS = 16
SUSPENDED_VERSION_ID = 'SUSPENDED-NO-QUALIFIED-VERSION'


class BulletinError(ValueError):
    """当班公报与训练版本登记的业务错误。"""


class TrainingUnavailable(BulletinError):
    """重训失败且没有可回退的旧版，当班必须暂停分派。"""


@dataclass(frozen=True, slots=True)
class TrainingBundle:
    """一次性切换的生效单元：特征、模型、校准区间必须同版配套。"""

    feature_fingerprint: str
    model_name: str
    model_fingerprint: str
    calibration_method: str
    calibration_parameters: tuple
    calibration_size: int
    training_keys: tuple[str, ...]
    train_digest: str
    calibration_digest: str
    replay_status: str
    replay_count: int
    replay_mae: float | None

    def __post_init__(self):
        if not self.feature_fingerprint or not self.model_fingerprint:
            raise BulletinError('训练版本缺少特征或模型凭证')
        if len(self.training_keys) < MIN_TRAINING_ROWS:
            raise BulletinError('训练实绩少于最低门槛，版本不可采信')
        if not self.calibration_parameters:
            raise BulletinError('校准区间缺失的版本不具备当班资格')
        if self.calibration_size <= 0:
            raise BulletinError('校准样本不足，版本不具备当班资格')
        if self.replay_status != 'READY' or not self.replay_count:
            raise BulletinError('回放未核验的版本不具备当班资格')

    @property
    def version_id(self):
        return f'{self.feature_fingerprint[:8]}-{self.model_fingerprint[:8]}-{self.calibration_digest[:8]}'

    def lineage(self):
        return {'version_id': self.version_id,
                'feature_fingerprint': self.feature_fingerprint,
                'model': self.model_name,
                'model_fingerprint': self.model_fingerprint,
                'calibration_method': self.calibration_method,
                'calibration_size': self.calibration_size,
                'calibration_digest': self.calibration_digest,
                'train_digest': self.train_digest,
                'training_records': len(self.training_keys),
                'replay_status': self.replay_status,
                'replay_count': self.replay_count,
                'replay_mae': self.replay_mae}


@dataclass(frozen=True, slots=True)
class RegisteredVersion:
    bundle: TrainingBundle
    built_at_day: int
    superseded_day: int | None = None

    @property
    def active(self):
        return self.superseded_day is None


@dataclass(frozen=True, slots=True)
class VoidNotice:
    key: str
    voided_day: int
    reason: str

    def __post_init__(self):
        if not self.key or self.voided_day < 0 or not self.reason:
            raise BulletinError('作废声明必须包含单号、工日和原因')

    def evidence(self):
        return {'单号': self.key, '作废工日': self.voided_day, '原因': self.reason}


@dataclass(frozen=True, slots=True)
class LateArrival:
    source_row: int
    key: str
    received: int
    cutoff: int
    code: str

    def evidence(self):
        return {'行号': self.source_row, '单号': self.key, '到站工日': self.received,
                '关窗工日': self.cutoff, '原因': self.code}


@dataclass(frozen=True, slots=True)
class BulletinTicket:
    """签发当时采信的单条估计，事后重算不得改写。"""

    key: str
    cohort: str
    state: str
    estimate: float
    lower: float | None
    upper: float | None
    cost: int
    reason: str

    def record(self):
        return {'单号': self.key, '作业区': self.cohort, '处置': self.state,
                '估时': self.estimate, '区间下限': self.lower, '区间上限': self.upper,
                '工位用量': self.cost, '原因码': self.reason}


@dataclass(frozen=True, slots=True)
class ShiftBulletin:
    bulletin_id: str
    shift_day: int
    cutoff_day: int
    published_day: int
    version: TrainingBundle | None
    data_fingerprint: str
    policy_fingerprint: str
    accepted_keys: tuple[str, ...]
    accepted_revision: tuple[tuple[str, int], ...]
    tickets: tuple[BulletinTicket, ...]
    capacity: int
    mode: str
    suspended: bool
    suspension_reason: str | None
    fallback_versions: tuple[str, ...] = field(default=())
    retrain_attempted: bool = False
    retrain_error: str | None = None
    closed_day: int | None = None

    def __post_init__(self):
        if self.suspended:
            if self.tickets or self.version is not None:
                raise BulletinError('暂停分派的公报不得携带估时票据或生效版本')
        elif not self.tickets or self.version is None:
            raise BulletinError('当班估时公报必须包含生效版本和票据，或显式暂停')
        if len(self.accepted_keys) != len(set(self.accepted_keys)):
            raise BulletinError('采信实绩单号不唯一')
        ticket_keys = {item.key for item in self.tickets}
        if ticket_keys - set(self.accepted_keys):
            raise BulletinError('票据引用了未采信的单据')

    @property
    def closed(self):
        return self.closed_day is not None

    @property
    def effective_version_id(self):
        return SUSPENDED_VERSION_ID if self.version is None else self.version.version_id

    def manifest(self):
        return {'bulletin_id': self.bulletin_id, '当班工日': self.shift_day,
                '关窗工日': self.cutoff_day, '签发工日': self.published_day,
                '状态': '已关窗' if self.closed else '当班中',
                '暂停分派': self.suspended, '暂停原因': self.suspension_reason,
                '生效版本': self.effective_version_id,
                '版本溯源': None if self.version is None else self.version.lineage(),
                '数据指纹': self.data_fingerprint, '策略指纹': self.policy_fingerprint,
                '采信单据数': len(self.accepted_keys),
                '回退版本': list(self.fallback_versions),
                '重训已尝试': self.retrain_attempted, '重训失败原因': self.retrain_error,
                '关窗工日戳': self.closed_day}
