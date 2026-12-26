"""Screen capture through DXGI Desktop Duplication, with two ways to shrink it.

  - "gpu": the graphics card shrinks the frame (mipmaps) and only a thumbnail of
    about 100 pixels wide is copied to system memory.
  - "cpu": the part of the frame the lights use is copied to system memory and
    sampled there. No shading work on the GPU, more memory traffic.

Windows keeps the desktop image on the GPU, so both start with a GPU copy.

`grab()` returns a small BGRA numpy array, or None if the picture has not changed.
It raises CaptureError when there is nothing to capture (locked, monitor gone...).

The COM calls go through ctypes by vtable index, as listed in dxgi1_2.h/d3d11.h.
"""
import ctypes as C
import uuid
from ctypes import wintypes as W

import numpy as np

THUMB_WIDTH = 100   # gpu: stop halving before the thumbnail gets narrower than this
CPU_STEP = 8        # cpu: read every 8th pixel in both directions
BLACK_LEVEL = 16    # 0-255, anything darker counts as black

_dxgi, _d3d11, _user32 = C.WinDLL("dxgi"), C.WinDLL("d3d11"), C.WinDLL("user32")

_WAIT_TIMEOUT = 0x887A0027
_NOT_FOUND = 0x887A0002


class CaptureError(Exception):
    pass


class _OutputDesc(C.Structure):
    _fields_ = [("name", W.WCHAR * 32), ("rect", W.RECT), ("attached", W.BOOL),
                ("rotation", W.UINT), ("hmonitor", W.HMONITOR)]


class _FrameInfo(C.Structure):
    _fields_ = [("last_present", C.c_int64), ("last_mouse", C.c_int64), ("frames", W.UINT),
                ("coalesced", W.BOOL), ("protected", W.BOOL), ("pointer", W.POINT),
                ("pointer_visible", W.BOOL), ("metadata_size", W.UINT), ("shape_size", W.UINT)]


class _TexDesc(C.Structure):
    _fields_ = [(n, W.UINT) for n in ("width", "height", "mips", "array", "format", "samples",
                                      "quality", "usage", "bind", "cpu", "misc")]


class _Mapped(C.Structure):
    _fields_ = [("data", C.c_void_p), ("row_pitch", W.UINT), ("depth_pitch", W.UINT)]


class _Box(C.Structure):
    _fields_ = [(n, W.UINT) for n in ("left", "top", "front", "right", "bottom", "back")]


class _DisplayDevice(C.Structure):
    _fields_ = [("cb", W.DWORD), ("name", W.WCHAR * 32), ("string", W.WCHAR * 128),
                ("flags", W.DWORD), ("id", W.WCHAR * 128), ("key", W.WCHAR * 128)]


_protos = {}


def _call(obj, index, *args, ok=()):
    """Call COM method `index` of `obj`; raise CaptureError if it fails."""
    argtypes = tuple(type(a) for a in args)
    proto = _protos.get(argtypes)
    if proto is None:
        proto = _protos[argtypes] = C.WINFUNCTYPE(C.c_uint32, C.c_void_p, *argtypes)
    vtable = C.cast(obj, C.POINTER(C.POINTER(C.c_void_p)))[0]
    hr = proto(vtable[index])(obj, *args)
    if hr & 0x80000000 and hr not in ok:
        raise CaptureError(f"DXGI error 0x{hr:08X}")
    return hr


def _call_void(obj, index, *args):
    vtable = C.cast(obj, C.POINTER(C.POINTER(C.c_void_p)))[0]
    C.WINFUNCTYPE(None, C.c_void_p, *(type(a) for a in args))(vtable[index])(obj, *args)


def _ref(x):
    return C.c_void_p(C.addressof(x))


def _iid(text):
    return (C.c_ubyte * 16)(*uuid.UUID(text).bytes_le)


_IID_FACTORY1 = _iid("770aae78-f26f-4dba-a829-253c83d1b387")
_IID_OUTPUT1 = _iid("00cddea8-939b-4b83-a340-a685226666cc")
_IID_TEXTURE2D = _iid("6f15aaf2-d208-4e89-9ab4-489535d34f9c")


def _release(*objs):
    for o in objs:
        if o:
            _call_void(o, 2)


def _outputs():
    """Yield (adapter, output, desc) for every attached monitor.
    The pointers are only valid until the next iteration."""
    factory = C.c_void_p()
    if _dxgi.CreateDXGIFactory1(_ref(_IID_FACTORY1), C.byref(factory)):
        raise CaptureError("could not open DXGI")
    try:
        a = 0
        while True:
            adapter = C.c_void_p()
            if _call(factory, 7, C.c_uint(a), _ref(adapter), ok=(_NOT_FOUND,)):
                return
            a += 1
            try:
                o = 0
                while True:
                    output = C.c_void_p()
                    if _call(adapter, 7, C.c_uint(o), _ref(output), ok=(_NOT_FOUND,)):
                        break
                    o += 1
                    try:
                        desc = _OutputDesc()
                        _call(output, 7, _ref(desc))
                        if desc.attached:
                            yield adapter, output, desc
                    finally:
                        _release(output)
            finally:
                _release(adapter)
    finally:
        _release(factory)


def _monitor_id(device_name):
    """Id of the physical monitor. Unlike its number, it stays the same when
    another monitor is turned off or unplugged."""
    dd = _DisplayDevice(cb=C.sizeof(_DisplayDevice))
    _user32.EnumDisplayDevicesW(device_name, 0, C.byref(dd), 1)
    return dd.id


def list_monitors():
    """[{"id", "width", "height", "primary"}, ...]"""
    out = []
    for _a, _o, d in _outputs():
        r = d.rect
        out.append({"id": _monitor_id(d.name), "width": r.right - r.left, "height": r.bottom - r.top,
                    "primary": r.left == 0 and r.top == 0})
    return out


class ScreenCapture:
    def __init__(self, monitor_id, mode="gpu", zones=()):
        """`monitor_id` None = primary monitor. `zones` are {x,y,w,h} fractions;
        cpu mode copies only the area around them, or everything if that is black."""
        self._gpu = mode == "gpu"
        self._dev = self._ctx = self._dup = self._small = self._staging = self._srv = None
        try:
            for adapter, output, desc in _outputs():
                r = desc.rect
                if (_monitor_id(desc.name) == monitor_id) if monitor_id else (r.left == r.top == 0):
                    self._open(adapter, output, desc, zones)
                    return
            raise CaptureError("monitor not connected")
        except Exception:
            self.close()
            raise

    def _open(self, adapter, output, desc, zones):
        self._dev, self._ctx, self._dup = C.c_void_p(), C.c_void_p(), C.c_void_p()
        hr = _d3d11.D3D11CreateDevice(adapter, 0, None, 0, None, 0, 7, C.byref(self._dev),
                                              None, C.byref(self._ctx)) & 0xFFFFFFFF
        if hr:
            raise CaptureError(f"D3D11 error 0x{hr:08X}")
        output1 = C.c_void_p()
        _call(output, 0, _ref(_IID_OUTPUT1), _ref(output1))
        try:
            _call(output1, 22, self._dev, _ref(self._dup))
        finally:
            _release(output1)

        # The duplicated image is not rotated; a portrait monitor comes in sideways.
        self._turns = {2: 3, 3: 2, 4: 1}.get(desc.rotation, 0)
        w, h = desc.rect.right - desc.rect.left, desc.rect.bottom - desc.rect.top
        if self._turns % 2:
            w, h = h, w
        self._box = None
        if self._gpu:
            self._level = 0
            while w >> (self._level + 1) >= THUMB_WIDTH and h >> (self._level + 1):
                self._level += 1
            self._small = self._texture(w, h, self._level + 1, usage=0, bind=0x28, misc=1)
            self._srv = C.c_void_p()
            _call(self._dev, 7, self._small, C.c_void_p(), _ref(self._srv))
            w, h = w >> self._level, h >> self._level
        elif zones and not self._turns:
            x0, y0 = min(z["x"] for z in zones), min(z["y"] for z in zones)
            x1, y1 = max(z["x"] + z["w"] for z in zones), max(z["y"] + z["h"] for z in zones)
            self._box = _Box(int(max(0, x0) * w), int(max(0, y0) * h), 0,
                             min(w, int(x1 * w) + 1), min(h, int(y1 * h) + 1), 1)
        self._w, self._h = w, h
        self._staging = self._texture(w, h, 1, usage=3, cpu=0x20000)

    def _texture(self, w, h, mips, usage, bind=0, cpu=0, misc=0):
        tex = C.c_void_p()
        desc = _TexDesc(w, h, mips, 1, 87, 1, 0, usage, bind, cpu, misc)   # 87 = BGRA8
        _call(self._dev, 5, _ref(desc), C.c_void_p(), _ref(tex))
        return tex

    def grab(self, timeout_ms):
        """Wait up to `timeout_ms` for the picture to change. Waiting is free."""
        info, res = _FrameInfo(), C.c_void_p()
        if _call(self._dup, 8, C.c_uint(timeout_ms), _ref(info), _ref(res), ok=(_WAIT_TIMEOUT,)):
            return None
        try:
            if not info.last_present:   # only the mouse moved
                return None
            tex = C.c_void_p()
            _call(res, 0, _ref(_IID_TEXTURE2D), _ref(tex))
            try:
                if self._gpu:
                    self._copy(self._small, tex, 0)
                    _call_void(self._ctx, 54, self._srv)
                    self._copy(self._staging, self._small, self._level)
                    return self._read()
                self._copy(self._staging, tex, 0, self._box)
                image = self._read()
                b = self._box
                if b and image[b.top // CPU_STEP:b.bottom // CPU_STEP,
                               b.left // CPU_STEP:b.right // CPU_STEP, :3].max(initial=0) <= BLACK_LEVEL:
                    self._copy(self._staging, tex, 0)
                    image = self._read()
                return image
            finally:
                _release(tex)
        finally:
            _release(res)
            _call(self._dup, 14)

    def _read(self):
        m = _Mapped()
        _call(self._ctx, 14, self._staging, C.c_uint(0), C.c_uint(1), C.c_uint(0), _ref(m))
        try:
            raw = (C.c_ubyte * (m.row_pitch * self._h)).from_address(m.data)
            img = np.frombuffer(raw, np.uint8).reshape(self._h, m.row_pitch)[:, :self._w * 4]
            img = img.reshape(self._h, self._w, 4)
            step = 1 if self._gpu else CPU_STEP
            return np.rot90(img[::step, ::step], self._turns).copy()
        finally:
            _call_void(self._ctx, 15, self._staging, C.c_uint(0))

    def _copy(self, dst, src, src_level, box=None):
        x, y = (box.left, box.top) if box else (0, 0)
        _call_void(self._ctx, 46, dst, C.c_uint(0), C.c_uint(x), C.c_uint(y), C.c_uint(0),
                   src, C.c_uint(src_level), _ref(box) if box else C.c_void_p())

    def close(self):
        _release(self._srv, self._small, self._staging, self._dup, self._ctx, self._dev)
        self._srv = self._small = self._staging = self._dup = self._ctx = self._dev = None
