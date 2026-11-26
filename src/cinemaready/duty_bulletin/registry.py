from collections import OrderedDict
from dataclasses import replace
import json
from pathlib import Path

from .contracts import BulletinError, RegisteredVersion, ShiftBulletin, TrainingBundle, VoidNotice


class VersionRegistry:
    """追加写的训练版本登记处。

    版本只能登记、停用（被新版替代）或因实绩作废而标记污染，不可删除或改写；
    当班回退只挑选校准齐全且未被污染的旧版。
    """

    def __init__(self):
        self._versions: OrderedDict[str, RegisteredVersion] = OrderedDict()
        self._voids: list[VoidNotice] = []
        self._bulletins: OrderedDict[str, ShiftBulletin] = OrderedDict()
        self._pollution: dict[str, set[str]] = {}

    # ---- 训练版本 -------------------------------------------------------

    def register(self, bundle: TrainingBundle, built_at_day: int):
        # 同数据重训得到同版指纹时幂等返回，保证重放/重复签发不报错
        existing = self._versions.get(bundle.version_id)
        if existing is not None:
            return existing
        for version_id, entry in self._versions.items():
            if entry.active:
                self._versions[version_id] = replace(entry, superseded_day=built_at_day)
        entry = RegisteredVersion(bundle, built_at_day)
        self._versions[bundle.version_id] = entry
        return entry

    def versions(self):
        return tuple(self._versions.values())

    def get(self, version_id: str):
        try:
            return self._versions[version_id]
        except KeyError:
            raise BulletinError(f'训练版本 {version_id} 未登记') from None

    def latest_active(self):
        for entry in reversed(self._versions.values()):
            if entry.active:
                return entry
        return None

    # ---- 实绩作废 -------------------------------------------------------

    def void_actual(self, notice: VoidNotice):
        if any(item.key == notice.key for item in self._voids):
            raise BulletinError(f'{notice.key} 的实绩已声明作废，不可重复登记')
        self._voids.append(notice)
        tainted = []
        for entry in self._versions.values():
            if notice.key in entry.bundle.training_keys:
                self._pollution.setdefault(entry.bundle.version_id, set()).add(notice.key)
                tainted.append(entry.bundle.version_id)
        return tuple(tainted)

    def voided_keys(self):
        return frozenset(notice.key for notice in self._voids)

    def is_polluted(self, version_id: str):
        return bool(self._pollution.get(version_id))

    def pollution(self, version_id: str):
        return frozenset(self._pollution.get(version_id, ()))

    def void_notices(self):
        return tuple(self._voids)

    def clean_fallback(self, current_id: str | None):
        """从新到旧找未用过作废实绩、校准齐全的旧版。"""

        for entry in reversed(self._versions.values()):
            if entry.bundle.version_id == current_id:
                continue
            if self.is_polluted(entry.bundle.version_id):
                continue
            yield entry

    # ---- 当班公报 -------------------------------------------------------

    def publish(self, bulletin: ShiftBulletin):
        if bulletin.bulletin_id in self._bulletins:
            raise BulletinError('当班公报编号重复，禁止覆盖既有签发记录')
        if bulletin.suspended:
            if bulletin.version is not None:
                raise BulletinError('暂停公报不得绑定生效版本')
        else:
            if bulletin.version is None:
                raise BulletinError('估时公报必须绑定生效版本')
            if self.is_polluted(bulletin.version.version_id):
                raise BulletinError('已被作废实绩污染的版本不得用于签发估时')
            self.get(bulletin.version.version_id)
        self._bulletins[bulletin.bulletin_id] = bulletin
        return bulletin

    def bulletins(self):
        return tuple(self._bulletins.values())

    def bulletin(self, bulletin_id: str):
        try:
            return self._bulletins[bulletin_id]
        except KeyError:
            raise BulletinError(f'当班公报 {bulletin_id} 未签发') from None

    def close_window(self, bulletin_id: str, closed_day: int):
        current = self.bulletin(bulletin_id)
        if current.closed:
            raise BulletinError('公报已关窗，关窗时点不可改写')
        if closed_day < current.published_day:
            raise BulletinError('关窗工日不得早于签发工日')
        sealed = replace(current, closed_day=closed_day)
        self._bulletins[bulletin_id] = sealed
        return sealed

    # ---- 持久化（仅追加快照，便于跨进程对账） -----------------------------

    def snapshot(self):
        return {'versions': [{'bundle': entry.bundle.lineage() | {
                                'training_keys': list(entry.bundle.training_keys),
                                'calibration_parameters': list(entry.bundle.calibration_parameters)},
                              'built_at_day': entry.built_at_day,
                              'superseded_day': entry.superseded_day}
                             for entry in self._versions.values()],
                'voids': [notice.evidence() for notice in self._voids],
                'pollution': {key: sorted(values) for key, values in self._pollution.items()},
                'bulletins': [item.manifest() for item in self._bulletins.values()]}

    def save(self, path: str | Path):
        target = Path(path)
        target.write_text(json.dumps(self.snapshot(), ensure_ascii=False, indent=2), encoding='utf-8')
        return target
