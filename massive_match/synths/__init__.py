from .base import Backend, Preset, select_presets
from .air import VacuumBackend, XpandBackend
from .dexed import DexedBackend
from .halion import HALionOneBackend
from .jade import JadeBackend
from .korg import M1Backend, TrinityBackend, TritonBackend, WavestationBackend
from .ni import FM8Backend, MassiveBackend
from .osirus import OsirusBackend
from .roland import RolandBackend
from .spectrasonics import SphereOneBackend, TrilianBackend
from .sylenth import SylenthBackend
from .vanguard import VanguardBackend
from .vstation import VStationBackend

__all__ = ["BACKENDS", "Backend", "Preset", "get", "select_presets"]

BACKENDS = {backend.name: backend for backend in (
    MassiveBackend(), FM8Backend(), OsirusBackend(), SphereOneBackend(), TrilianBackend(), XpandBackend(),
    VacuumBackend(), RolandBackend('JV-1080'), RolandBackend('XV-5080'), TritonBackend(), TrinityBackend(),
    M1Backend(), WavestationBackend(), JadeBackend(), HALionOneBackend(), VanguardBackend(), VStationBackend(),
    SylenthBackend(), DexedBackend())}


def get(name) -> Backend:
    try:
        return BACKENDS[name]
    except KeyError:
        raise ValueError(f'Unknown synth {name!r}; choose one of: {", ".join(BACKENDS)}.') from None
