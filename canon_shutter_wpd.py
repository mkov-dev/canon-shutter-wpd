#!/usr/bin/env python3
"""Read Canon EOS shutter counters over USB on Windows — no driver replacement.

Talks to the camera through the inbox WPD/MTP driver's PTP pass-through
(WPD_COMMAND_MTP_EXT_* commands), using Canon's EOS event channel:

    GetDeviceInfo -> [EOS_GetDeviceInfoEx] -> SetEventMode(1) -> GetEvent
    [-> RequestDevicePropValue(0xD167) -> GetEvent] -> SetEventMode(0)

Counters:
    0xD1AC  ShutterCounter         exact total (older EOS bodies publish it)
    0xD167  ShutterReleaseCounter  [size, 1, counterA, counterB]; newer bodies
                                   (250D, 850D, 90D, EOS R...) round up to 1000

Everything sent is read-only; event mode is always restored. Requires Windows
10/11, Python 3.10+ and `comtypes`. Tested on an EOS 250D (firmware 1.0.3).

Protocol flow after RCount Desktop (MIT, (c) 2026 WhiteAvocad0);
VT_UINT parameter detail after WpdMtp (MIT, (c) 2016 Kohta Kon).
See THIRD_PARTY_NOTICES.md.
"""
import argparse
import ctypes
import json
import os
import struct
import sys
import tempfile
import time
from ctypes import (POINTER, WINFUNCTYPE, byref, c_ubyte, c_ulong, c_void_p,
                    c_wchar_p, cast)

import comtypes
from comtypes import GUID, CoCreateInstance

wpd = None


def load_wpd():
    """Load the WPD COM wrappers; in a frozen (PyInstaller) app the generated
    module must go to a writable directory, not site-packages."""
    global wpd
    if wpd is not None:
        return wpd
    import comtypes.client
    if getattr(sys, "frozen", False):
        gen_dir = os.path.join(tempfile.gettempdir(), "canon_shutter_wpd_comtypes")
        os.makedirs(gen_dir, exist_ok=True)
        comtypes.client.gen_dir = gen_dir
    wpd = comtypes.client.GetModule(r"C:\Windows\System32\PortableDeviceApi.dll")
    _init_keys()
    return wpd

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
SECURITY_IMPERSONATION = 0x00020000
READ_CHUNK = 64 * 1024
MAX_REPLY = 4 * 1024 * 1024

OP_GET_DEVICE_INFO = 0x1001
OP_EOS_GET_DEVICE_INFO_EX = 0x9108
OP_EOS_SET_EVENT_MODE = 0x9115
OP_EOS_GET_EVENT = 0x9116
OP_EOS_REQUEST_PROP = 0x9127
PROP_SHUTTER_COUNTER = 0xD1AC
PROP_SHUTTER_RELEASE_COUNTER = 0xD167
EVENT_PROP_CHANGED = 0xC189
RC_OK = 0x2001

HUNG_DEVICE_HRESULT = 0x802A0006  # E_WPD_DEVICE_IS_HUNG


def key(guid, pid):
    k = wpd._tagpropertykey()
    k.fmtid = GUID("{" + guid + "}")
    k.pid = pid
    return k


def _init_keys():
    global K_CLIENT_NAME, K_CLIENT_MAJOR, K_CLIENT_MINOR, K_CLIENT_REVISION
    global K_CLIENT_QOS, K_CLIENT_ACCESS, K_CMD_CATEGORY, K_CMD_ID, K_COMMON_HRESULT
    global K_EXEC_NO_DATA, K_EXEC_DATA_READ, K_READ_DATA, K_END_TRANSFER
    global K_OP_CODE, K_OP_PARAMS, K_RESPONSE_CODE, K_TRANSFER_CONTEXT
    global K_TOTAL_SIZE, K_BYTES_TO_READ, K_BYTES_READ, K_TRANSFER_DATA
    K_CLIENT_NAME = key("204d9f0c-2292-4080-9f42-40664e70f859", 2)
    K_CLIENT_MAJOR = key("204d9f0c-2292-4080-9f42-40664e70f859", 3)
    K_CLIENT_MINOR = key("204d9f0c-2292-4080-9f42-40664e70f859", 4)
    K_CLIENT_REVISION = key("204d9f0c-2292-4080-9f42-40664e70f859", 5)
    K_CLIENT_QOS = key("204d9f0c-2292-4080-9f42-40664e70f859", 8)
    K_CLIENT_ACCESS = key("204d9f0c-2292-4080-9f42-40664e70f859", 9)
    K_CMD_CATEGORY = key("f0422a9c-5dc8-4440-b5bd-5df28835658a", 1001)
    K_CMD_ID = key("f0422a9c-5dc8-4440-b5bd-5df28835658a", 1002)
    K_COMMON_HRESULT = key("f0422a9c-5dc8-4440-b5bd-5df28835658a", 1003)
    MTP = "4d545058-1a2e-4106-a357-771e0819fc56"
    K_EXEC_NO_DATA = key(MTP, 12)
    K_EXEC_DATA_READ = key(MTP, 13)
    K_READ_DATA = key(MTP, 15)
    K_END_TRANSFER = key(MTP, 17)
    K_OP_CODE = key(MTP, 1001)
    K_OP_PARAMS = key(MTP, 1002)
    K_RESPONSE_CODE = key(MTP, 1003)
    K_TRANSFER_CONTEXT = key(MTP, 1006)
    K_TOTAL_SIZE = key(MTP, 1007)
    K_BYTES_TO_READ = key(MTP, 1008)
    K_BYTES_READ = key(MTP, 1009)
    K_TRANSFER_DATA = key(MTP, 1012)

# These coclasses are absent from PortableDeviceApi.dll's type library;
# CLSIDs are from the Windows SDK (cross-checked against windows-rs metadata).
CLSID_VALUES = GUID("{0c15d503-d017-47ce-9016-7b3f978721cc}")
CLSID_PROPVARIANT_COLL = GUID("{08a99e2f-6d6d-4b80-af5a-baf2bcbe4cb9}")


def new_values():
    return CoCreateInstance(CLSID_VALUES, interface=wpd.IPortableDeviceValues)


def co_task_mem_free(ptr):
    if ptr:
        ctypes.windll.ole32.CoTaskMemFree(ptr)


class WpdError(Exception):
    def __init__(self, hresult):
        self.hresult = hresult & 0xFFFFFFFF
        hint = ""
        if self.hresult == HUNG_DEVICE_HRESULT:
            hint = (" The camera's PTP stack is hung — turn the camera OFF and ON again"
                    " (or reconnect USB) and retry.")
        elif self.hresult in (0x800700AA, 0x80070020):
            hint = " The camera is busy — close EOS Utility and any other camera app, then retry."
        super().__init__(f"WPD command failed: 0x{self.hresult:08X}.{hint}")


class Session:
    def __init__(self, pnp_id):
        self.pnp_id = pnp_id
        self.write_access = False
        self.log = []
        self.device = self._connect(GENERIC_READ)

    def _connect(self, access):
        info = new_values()
        info.SetStringValue(byref(K_CLIENT_NAME), "canon-shutter-wpd")
        info.SetUnsignedIntegerValue(byref(K_CLIENT_MAJOR), 1)
        info.SetUnsignedIntegerValue(byref(K_CLIENT_MINOR), 0)
        info.SetUnsignedIntegerValue(byref(K_CLIENT_REVISION), 0)
        info.SetUnsignedIntegerValue(byref(K_CLIENT_QOS), SECURITY_IMPERSONATION)
        info.SetUnsignedIntegerValue(byref(K_CLIENT_ACCESS), access)
        dev = CoCreateInstance(wpd.PortableDeviceFTM._reg_clsid_, interface=wpd.IPortableDevice)
        dev.Open(self.pnp_id, info)
        return dev

    def close(self):
        try:
            self.device.Close()
        except Exception:
            pass

    def _command(self, cmd_key, fill):
        params = new_values()
        cat = GUID(cmd_key.fmtid)
        params.SetGuidValue(byref(K_CMD_CATEGORY), byref(cat))
        params.SetUnsignedIntegerValue(byref(K_CMD_ID), cmd_key.pid)
        fill(params)
        results = self.device.SendCommand(0, params)
        hr = int(results.GetErrorValue(byref(K_COMMON_HRESULT)))
        if hr != 0:
            raise WpdError(hr)
        return results

    def _fill_op(self, params, code, op_params):
        coll = CoCreateInstance(CLSID_PROPVARIANT_COLL, interface=wpd.IPortableDevicePropVariantCollection)
        for p in op_params:
            v = wpd.tag_inner_PROPVARIANT()
            # VT_UINT (19), NOT VT_UI4: the MTP driver rejects VT_UI4 params
            # with ERROR_INVALID_DATA (0x8007000D).
            v.vt = 19
            getattr(v, "__MIDL____MIDL_itf_PortableDeviceApi_0001_00000001").ulVal = p
            coll.Add(byref(v))
        params.SetUnsignedIntegerValue(byref(K_OP_CODE), code)
        params.SetIPortableDevicePropVariantCollectionValue(byref(K_OP_PARAMS), coll)

    def _response_code(self, results):
        return results.GetUnsignedIntegerValue(byref(K_RESPONSE_CODE)) & 0xFFFF

    def _read_all(self, context, total):
        data = bytearray()
        while len(data) < total:
            want = min(total - len(data), READ_CHUNK)
            scratch = (c_ubyte * want)()

            def fill(p):
                p.SetStringValue(byref(K_TRANSFER_CONTEXT), context)
                p.SetUnsignedIntegerValue(byref(K_BYTES_TO_READ), want)
                p.SetBufferValue(byref(K_TRANSFER_DATA), scratch, want)

            results = self._command(K_READ_DATA, fill)
            got = results.GetUnsignedIntegerValue(byref(K_BYTES_READ))
            ptr, size = results.GetBufferValue(byref(K_TRANSFER_DATA))
            n = min(got, size, want)
            if ptr and n:
                data += ctypes.string_at(ptr, n)
            co_task_mem_free(ptr)
            if n == 0:
                break
        return bytes(data)

    def send(self, name, code, op_params=(), data_in=False):
        try:
            reply = self._execute(code, op_params, data_in)
        except comtypes.COMError as e:
            # Some driver builds refuse MTP-extension commands on a read-only
            # handle; reopen once with read|write and resend. This is only the
            # WPD handle mask — no data-out phase is ever sent to the camera.
            if (e.hresult & 0xFFFFFFFF) == 0x80070005 and not self.write_access:
                self.device.Close()
                self.device = self._connect(GENERIC_READ | GENERIC_WRITE)
                self.write_access = True
                reply = self._execute(code, op_params, data_in)
            else:
                raise
        rc, data = reply
        self.log.append({"op": name, "code": f"0x{code:04X}", "params": list(op_params),
                         "response": f"0x{rc:04X}", "data_bytes": len(data)})
        return rc, data

    def _execute(self, code, op_params, data_in):
        if not data_in:
            results = self._command(K_EXEC_NO_DATA, lambda p: self._fill_op(p, code, op_params))
            return self._response_code(results), b""
        started = self._command(K_EXEC_DATA_READ, lambda p: self._fill_op(p, code, op_params))
        context = started.GetStringValue(byref(K_TRANSFER_CONTEXT))
        total = started.GetUnsignedIntegerValue(byref(K_TOTAL_SIZE))
        if total > MAX_REPLY:
            raise WpdError(0x8007000D)
        data = b""
        read_err = None
        try:
            data = self._read_all(context, total)
        except Exception as e:
            read_err = e
        # Always end the transfer so the driver releases its context.
        ended = self._command(K_END_TRANSFER, lambda p: p.SetStringValue(byref(K_TRANSFER_CONTEXT), context))
        if read_err:
            raise read_err
        return self._response_code(ended), data


def _parse_di(d, compact):
    # compact=True: the WPD/MTP inbox driver synthesizes its own DeviceInfo
    # (u8 FunctionalMode, u16 format arrays, u8 string lengths) instead of
    # passing the camera's standard PTP dataset through. Both layouts occur
    # in the wild; the vendor extension id is Microsoft's (6), not Canon's.
    o = 0

    def u8():
        nonlocal o
        v = d[o]
        o += 1
        return v

    def u16():
        nonlocal o
        v = struct.unpack_from("<H", d, o)[0]
        o += 2
        return v

    def u32():
        nonlocal o
        v = struct.unpack_from("<I", d, o)[0]
        o += 4
        return v

    def arr16():
        return [u16() for _ in range(u32())]

    def arr_fmt():
        return [u16() if compact else u32() for _ in range(u32())]

    def s(n=None):
        nonlocal o
        if n is None:
            n = u8() if compact else u16()
        txt = d[o:o + 2 * n].decode("utf-16-le").rstrip("\0")
        o += 2 * n
        return txt

    info = {}
    info["standard_version"] = u16()
    info["vendor_ext_id"] = u32()
    info["vendor_ext_version"] = u16()
    info["vendor_ext_desc"] = s(u16())
    info["functional_mode"] = u8() if compact else u16()
    info["operations"] = arr16()
    info["events"] = arr16()
    info["device_props"] = arr16()
    info["capture_formats"] = arr_fmt()
    info["image_formats"] = arr_fmt()
    info["manufacturer"] = s()
    info["model"] = s()
    info["device_version"] = s()
    info["serial"] = s()
    return info, o


def parse_device_info(d):
    for compact in (False, True):
        try:
            info, consumed = _parse_di(d, compact)
            if consumed == len(d):
                return info
        except (struct.error, IndexError, UnicodeDecodeError):
            pass
    raise ValueError(f"DeviceInfo dataset ({len(d)} bytes) matches neither PTP nor WPD layout")


def event_prop_values(data):
    """Canon EOS GetEvent stream: records of (u32 size, u32 type, payload).
    Type 0xC189 = property value changed: (u32 property code, value bytes)."""
    out = []
    o = 0
    for _ in range(4096):
        if o + 8 > len(data):
            break
        size, kind = struct.unpack_from("<II", data, o)
        if size < 8 or size > len(data) - o or (size == 8 and kind == 0):
            break
        if kind == EVENT_PROP_CHANGED and size >= 12:
            code = struct.unpack_from("<I", data, o + 8)[0]
            out.append((code, data[o + 12:o + size]))
        o += size
    return out


def words(value):
    return [w[0] for w in struct.iter_unpack("<I", value[:len(value) // 4 * 4])]


def interpret(values):
    for code, value in reversed(values):
        if code == PROP_SHUTTER_COUNTER:
            w = words(value)
            if w:
                return {"source": "0xD1AC", "total": w[0], "mechanical": None,
                        "precision": "exact", "raw_words": w}
    for code, value in reversed(values):
        if code == PROP_SHUTTER_RELEASE_COUNTER:
            w = words(value)
            if len(w) >= 4 and w[0] == len(value):
                precision = "thousands" if w[2] % 1000 == 0 and w[3] % 1000 == 0 else "unverified"
                # EOS R5 layout is [16,1,mechanical,total]; the 250D sends the
                # larger counter first. Total >= mechanical always holds, so
                # assign by magnitude rather than position.
                total, mechanical = max(w[2], w[3]), min(w[2], w[3])
                out = {"source": "0xD167", "total": total, "mechanical": mechanical,
                       "precision": precision, "raw_words": w}
                if w[2] > w[3]:
                    out["note"] = "counter order differs from EOS R layout; assigned by magnitude"
                return out
            return {"source": "0xD167", "total": None, "mechanical": None,
                    "precision": "unverified", "raw_words": w,
                    "reason": "unfamiliar counter layout"}
    return None


def list_canon_devices():
    load_wpd()
    mgr = CoCreateInstance(wpd.PortableDeviceManager._reg_clsid_, interface=wpd.IPortableDeviceManager)
    mgr.RefreshDeviceList()
    # comtypes' [in,out] wrapper for GetDevices loses the count; call vtable slot 3 directly.
    vtbl = cast(cast(mgr, POINTER(c_void_p))[0], POINTER(c_void_p))
    get_devices = WINFUNCTYPE(ctypes.HRESULT, c_void_p, POINTER(c_wchar_p), POINTER(c_ulong))(vtbl[3])
    count = c_ulong(0)
    get_devices(mgr, None, byref(count))
    if count.value == 0:
        return []
    arr = (c_wchar_p * count.value)()
    got = c_ulong(count.value)
    get_devices(mgr, arr, byref(got))
    return [arr[i] for i in range(got.value) if arr[i] and "vid_04a9" in arr[i].lower()]


def read_camera(pnp_id):
    load_wpd()
    s = Session(pnp_id)
    report = {"pnp_id": pnp_id, "time": time.strftime("%Y-%m-%d %H:%M:%S")}
    try:
        rc, data = s.send("GetDeviceInfo", OP_GET_DEVICE_INFO, data_in=True)
        if rc != RC_OK or not data:
            report["error"] = f"GetDeviceInfo failed: 0x{rc:04X}"
            return report
        info = parse_device_info(data)
        report["model"] = info["model"]
        report["manufacturer"] = info["manufacturer"]
        report["firmware"] = info["device_version"]
        report["serial"] = info["serial"]
        ops = info["operations"]
        report["operations_supported"] = [f"0x{o:04X}" for o in ops]
        if OP_EOS_SET_EVENT_MODE not in ops or OP_EOS_GET_EVENT not in ops:
            report["error"] = "camera does not offer the Canon EOS event channel over USB"
            return report
        if OP_EOS_GET_DEVICE_INFO_EX in ops:
            s.send("EOS_GetDeviceInfoEx", OP_EOS_GET_DEVICE_INFO_EX, data_in=True)
        values = []
        rc, _ = s.send("EOS_SetEventMode(1)", OP_EOS_SET_EVENT_MODE, [1])
        try:
            if rc == RC_OK:
                rc, data = s.send("EOS_GetEvent", OP_EOS_GET_EVENT, data_in=True)
                if rc == RC_OK:
                    values = event_prop_values(data)
                have = any(c in (PROP_SHUTTER_COUNTER, PROP_SHUTTER_RELEASE_COUNTER) for c, _ in values)
                # Only ever request 0xD167. Requesting 0xD1AC on a body that
                # does not publish it (e.g. EOS 250D) HANGS the camera's PTP
                # stack until a power cycle. Bodies with an exact counter
                # publish 0xD1AC spontaneously in the first GetEvent.
                if not have and OP_EOS_REQUEST_PROP in ops:
                    s.send("EOS_RequestDevicePropValue(0xD167)", OP_EOS_REQUEST_PROP,
                           [PROP_SHUTTER_RELEASE_COUNTER])
                    rc, data = s.send("EOS_GetEvent", OP_EOS_GET_EVENT, data_in=True)
                    if rc == RC_OK:
                        values += event_prop_values(data)
        finally:
            try:
                s.send("EOS_SetEventMode(0)", OP_EOS_SET_EVENT_MODE, [0])
            except Exception as e:
                report["event_mode_restore_error"] = str(e)
        report["event_props_seen"] = sorted({f"0x{c:04X}" for c, _ in values})
        reading = interpret(values)
        if reading:
            report.update(reading)
        else:
            report["error"] = "camera did not report a shutter counter over USB"
        return report
    finally:
        report["log"] = s.log
        s.close()


def print_summary(r):
    if "error" in r:
        print(f"  ERROR: {r['error']}")
        return
    print(f"  Model:      {r.get('model')}  (firmware {r.get('firmware')})")
    src = r.get("source")
    if src == "0xD1AC":
        print(f"  Shutter count (exact): {r['total']}")
    elif src == "0xD167":
        t, m = r.get("total"), r.get("mechanical")
        if r.get("precision") == "thousands":
            print(f"  Total releases:      {t}  (true value {t - 999}-{t}, rounded up to 1000)")
            if m is not None:
                print(f"  Mechanical shutter:  {m}  (true value {m - 999}-{m}, rounded up to 1000)")
        else:
            print(f"  Counters (unverified layout): total={t} mechanical={m} raw={r.get('raw_words')}")
        if r.get("note"):
            print(f"  Note: {r['note']}")
    else:
        print(f"  No counter found. Raw report: {json.dumps(r)}")


def self_test():
    def s_utf16(t):
        u = t.encode("utf-16-le") + b"\0\0"
        return struct.pack("<H", len(u) // 2) + u

    ops = [0x1001, 0x9108, 0x9115, 0x9116, 0x9127]
    std = struct.pack("<HIHHH", 100, 11, 100, 0, 0)
    std += struct.pack("<I", len(ops)) + b"".join(struct.pack("<H", o) for o in ops)
    for _ in range(4):
        std += struct.pack("<I", 0)
    for t in ["Canon Inc.", "Canon EOS 5D Mark III", "3-1.3.3", "000000000000"]:
        std += s_utf16(t)
    info = parse_device_info(std)
    assert info["model"] == "Canon EOS 5D Mark III" and 0x9115 in info["operations"]

    compact = struct.pack("<HIHH", 100, 6, 100, 0) + b"\0"
    compact += struct.pack("<I", len(ops)) + b"".join(struct.pack("<H", o) for o in ops)
    for _ in range(2):  # events, device props (empty)
        compact += struct.pack("<I", 0)
    for arr in ([0x3801], [0x3001, 0x3801, 0xB103]):
        compact += struct.pack("<I", len(arr)) + b"".join(struct.pack("<H", x) for x in arr)
    for t in ["Canon.Inc", "Canon EOS 250D", "3-1.0.3", "0" * 32]:
        compact += bytes([len(t) + 1]) + t.encode("utf-16-le") + b"\0\0"
    info = parse_device_info(compact)
    assert info["model"] == "Canon EOS 250D" and info["vendor_ext_id"] == 6

    def rec(kind, code, val):
        return struct.pack("<II", 12 + len(val), kind) + struct.pack("<I", code) + val

    val = b"".join(struct.pack("<I", x) for x in [16, 1, 96000, 114000])
    ev = rec(0xC189, 0xD167, val) + struct.pack("<II", 8, 0)
    vals = event_prop_values(ev)
    assert vals == [(0xD167, val)]
    r = interpret(vals)
    assert (r["total"], r["mechanical"], r["precision"]) == (114000, 96000, "thousands")

    val = b"".join(struct.pack("<I", x) for x in [16, 1, 23000, 22000])
    r = interpret(event_prop_values(rec(0xC189, 0xD167, val) + struct.pack("<II", 8, 0)))
    assert (r["total"], r["mechanical"]) == (23000, 22000) and "note" in r

    ev = rec(0xC189, 0xD1AC, struct.pack("<I", 95595)) + struct.pack("<II", 8, 0)
    r = interpret(event_prop_values(ev))
    assert r["total"] == 95595 and r["precision"] == "exact"
    print("self-test OK (DeviceInfo both layouts, GetEvent parsing, R5/250D/exact counters)")


def main():
    ap = argparse.ArgumentParser(description="Read Canon EOS shutter counters over USB via Windows WPD (read-only).")
    ap.add_argument("--json", metavar="PATH", help="save the full JSON report to PATH")
    ap.add_argument("--list", action="store_true", help="list connected Canon WPD devices and exit")
    ap.add_argument("--self-test", action="store_true", help="run parser self-tests (no camera needed)")
    args = ap.parse_args()

    if args.self_test:
        self_test()
        return
    if sys.platform != "win32":
        print("This tool must run on Windows (Windows Python, not WSL).")
        sys.exit(1)
    devices = list_canon_devices()
    if args.list:
        for d in devices:
            print(d)
        if not devices:
            print("No Canon WPD device found.")
        return
    if not devices:
        print("No Canon WPD device found. Connect the camera, turn it on, disable its Wi-Fi,")
        print("close EOS Utility, and disable auto power-off while reading.")
        sys.exit(1)
    reports = []
    for pnp in devices:
        print(f"Probing {pnp}")
        try:
            r = read_camera(pnp)
        except WpdError as e:
            r = {"pnp_id": pnp, "error": str(e)}
        except Exception as e:
            r = {"pnp_id": pnp, "error": f"{type(e).__name__}: {e}"}
        reports.append(r)
        print_summary(r)
    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(reports, f, indent=2, ensure_ascii=False)
        print(f"Saved {args.json}")


if __name__ == "__main__":
    main()
