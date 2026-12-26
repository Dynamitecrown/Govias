"""Two Windows features the sync uses: E-core pinning and display on/off events."""
import ctypes as C
import uuid
from ctypes import wintypes as W

_k32 = C.WinDLL("kernel32", use_last_error=True)
_k32.GetCurrentProcess.restype = W.HANDLE
_k32.SetProcessAffinityMask.argtypes = [W.HANDLE, C.c_size_t]
_k32.GetProcessAffinityMask.argtypes = [W.HANDLE, C.POINTER(C.c_size_t), C.POINTER(C.c_size_t)]


def e_core_mask():
    """Affinity mask of the E-cores, or 0 if this CPU has only one kind of core."""
    size = W.ULONG()
    _k32.GetSystemCpuSetInformation(None, 0, C.byref(size), None, 0)
    buf = (C.c_ubyte * size.value)()
    if not _k32.GetSystemCpuSetInformation(buf, size, C.byref(size), None, 0):
        return 0
    cores, pos = [], 0
    while pos < size.value:   # SYSTEM_CPU_SET_INFORMATION entries
        length = int.from_bytes(bytes(buf[pos:pos + 4]), "little")
        group, logical, efficiency = buf[pos + 12], buf[pos + 14], buf[pos + 18]
        # shortcut: processor group 0 only, extend if a hybrid CPU ever has more than 64 threads
        if group == 0:
            cores.append((efficiency, logical))
        pos += length
    slowest = min(e for e, _ in cores)
    if all(e == slowest for e, _ in cores):
        return 0
    return sum(1 << logical for e, logical in cores if e == slowest)


def use_e_cores_only(enabled):
    """Keep this whole process on the E-cores, or let it use every core again."""
    proc, system = C.c_size_t(), C.c_size_t()
    handle = _k32.GetCurrentProcess()
    _k32.GetProcessAffinityMask(handle, C.byref(proc), C.byref(system))
    mask = (enabled and e_core_mask()) or system.value
    return bool(_k32.SetProcessAffinityMask(handle, mask))


class _Subscribe(C.Structure):
    _CALLBACK = C.WINFUNCTYPE(W.ULONG, C.c_void_p, W.ULONG, C.c_void_p)
    _fields_ = [("callback", _CALLBACK), ("context", C.c_void_p)]


_CONSOLE_DISPLAY_STATE = (C.c_ubyte * 16)(*uuid.UUID("6fe69556-704a-47a0-8f24-c28d936fda47").bytes_le)


class DisplayPower:
    """`.on` is False while Windows has the displays turned off."""

    def __init__(self):
        self.on = True

        def changed(_context, event, setting):
            if event == 0x8013 and setting:   # PBT_POWERSETTINGCHANGE: GUID, length, value
                self.on = C.cast(setting, C.POINTER(W.DWORD))[5] != 0
            return 0

        self._params = _Subscribe(_Subscribe._CALLBACK(changed), None)   # must outlive the registration
        self._handle = C.c_void_p()
        self._dll = C.WinDLL("powrprof")
        self._dll.PowerSettingRegisterNotification(_CONSOLE_DISPLAY_STATE, 2, C.byref(self._params),
                                                   C.byref(self._handle))

    def close(self):
        if self._handle:
            self._dll.PowerSettingUnregisterNotification(self._handle)
            self._handle = None
