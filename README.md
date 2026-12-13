# canon-shutter-wpd

Read the **shutter count** (shutter actuations) of a Canon EOS camera over USB on
**Windows** — free, read-only, **no driver replacement**. Uses the inbox WPD/MTP
driver's PTP pass-through, so Explorer and EOS Utility keep working.

## For photographers: just download and run

1. Download **`CanonShutterCount.exe`** from the [latest release](../../releases/latest).
2. Double-click it. The window reads the camera automatically.
3. Press **Read shutter count** again any time; **Copy report** puts the result on the clipboard.

No Python, no command line. The interface is available in English and Russian
(language selector in the top-right corner; the choice is remembered). The
default follows the Windows display language.

> **Windows SmartScreen** may warn about an unsigned app: click **More info →
> Run anyway**. The build is unsigned (code-signing certificates cost money);
> the source is fully public and you can build the exe yourself — see below.
> Some antiviruses flag PyInstaller bundles heuristically; this is a false
> positive — check the source or build it yourself if in doubt.

**Prepare the camera:** connect via USB, power ON, **disable Wi-Fi on the camera**
(enabled Wi-Fi blocks the USB port), close EOS Utility and other camera apps,
and disable auto power-off while reading.

```
  Model:      Canon EOS 250D  (firmware 1.0.3)
  Total releases:      45000  (true value 44001-45000, rounded up to 1000)
  Mechanical shutter:  43000  (true value 42001-43000, rounded up to 1000)
```

## Precision: a firmware property, not a tool limitation

Canon DSLRs do **not** store the shutter count in EXIF/CR3 files, and on DIGIC 6+
bodies the old EDSDK trick no longer works. But the camera still reports its
counters over USB through Canon's EOS event channel — the same channel paid tools
use.

| Counter property | Bodies | Precision |
|---|---|---|
| `0xD1AC` ShutterCounter | older EOS (DIGIC 4/5 era) | exact |
| `0xD167` ShutterReleaseCounter | newer EOS (250D, 850D, 90D, EOS R series, …) | rounded **up to the next 1000** |

For a rounded counter the true value lies in `[N-999, N]`. An exact number on
those bodies is only available from Canon's service software (service center).
(The factory service-script SD-card method works on EOS R bodies but **not** on
the 250D — tested.)

## For technical users: Python CLI

Requires Windows 10/11, Python 3.10+ (tested on 3.14), `pip install comtypes`.
Must run under **Windows Python**, not WSL.

```
python canon_shutter_wpd.py                 # read all connected Canon cameras
python canon_shutter_wpd.py --json out.json # also save a full JSON report
python canon_shutter_wpd.py --list          # list Canon WPD devices
python canon_shutter_wpd.py --self-test     # parser self-tests, no camera needed
```

The JSON report contains the model, firmware, raw counter words, every PTP
operation sent with its response code, and all event property codes seen — useful
when adding support for a new body.

## Build the exe from source

```
pip install comtypes pyinstaller
pyinstaller --onefile --windowed --name CanonShutterCount --collect-submodules comtypes shutter_gui.py
```

The result is `dist/CanonShutterCount.exe`. The GitHub Actions workflow
(`.github/workflows/release.yml`) does the same on `windows-latest` and attaches
the exe to every published release.

## How it works

1. `GetDeviceInfo` (0x1001) through WPD's MTP-extension commands
   (`WPD_COMMAND_MTP_EXT_EXECUTE_COMMAND_WITH_*` / `READ_DATA` / `END_DATA_TRANSFER`).
2. `EOS_GetDeviceInfoEx` (0x9108) if advertised.
3. `EOS_SetEventMode(1)` (0x9115) → `EOS_GetEvent` (0x9116); the camera pushes
   property-change records (type `0xC189`), among them the shutter counters.
4. If no counter arrived, `EOS_RequestDevicePropValue(0xD167)` (0x9127) and
   `GetEvent` again. **Only 0xD167 is ever requested** — see safety below.
5. `EOS_SetEventMode(0)` — always, even after errors.

Counter layouts:

- `0xD1AC`: first u32 = exact total.
- `0xD167`: `[byte_size, 1, counterA, counterB]`. On the EOS R5 this is
  `[16, 1, mechanical, total]` (verified against real counts); the EOS 250D
  sends the larger counter first, so the script assigns by magnitude
  (total ≥ mechanical always holds).

### Safety

- Every operation sent is **read-only**. No settings are changed, nothing is
  written to the card, no data-out phase is ever sent.
- **Never request `0xD1AC` on bodies that don't publish it.** On the EOS 250D,
  `RequestDevicePropValue(0xD1AC)` hangs the camera's PTP stack
  (`E_WPD_DEVICE_IS_HUNG`, 0x802A0006) until the camera is power-cycled. Bodies
  with an exact counter publish `0xD1AC` spontaneously; the script never asks
  for it.
- If the camera was left in a hung state by other software: turn it off and on.

## Implementation notes (WPD + comtypes gotchas)

These cost real debugging time; keep them in mind when porting:

- **Operation parameters must be `VT_UINT` (19)**, not `VT_UI4` (3) — the MTP
  driver answers `ERROR_INVALID_DATA` (0x8007000D) otherwise.
- **The WPD driver synthesizes its own `DeviceInfo`** in a compact layout
  (u8 FunctionalMode, u16 format arrays, u8 string lengths, Microsoft vendor
  extension id 6) instead of passing the camera's standard PTP dataset through.
  `ObjectInfo` is likewise synthesized with u8 string lengths. The parser
  accepts both layouts.
- **`IPortableDeviceManager.GetDevices`** needs a direct vtable call (slot 3):
  comtypes' `[in,out]` wrapper loses the device count.
- **`PortableDeviceValues` / `PortableDevicePropVariantCollection` coclasses**
  are absent from `PortableDeviceApi.dll`'s type library — create them by CLSID
  (`0c15d503-…` / `08a99e2f-…`, from the Windows SDK).
- **COM is per-thread**: initialize it on every thread that talks to WPD
  (the GUI does `CoInitializeEx` on its worker thread).
- In a **PyInstaller-frozen** app, point `comtypes.client.gen_dir` at a writable
  directory before `GetModule` (see `load_wpd()`).
- On the 250D, `GetObjectHandles` with parent `0` returns **all** objects;
  `0xFFFFFFFF` returns root only (opposite of the usual PTP convention).

## Tested

- **Canon EOS 250D** (Rebel SL3 / Kiss X10), firmware 1.0.3, Windows 11:
  counters read live and stable across reconnects; file system enumerated;
  GUI exe verified on the same camera.
- Protocol flow verified against RCount Desktop's published EOS R5 measurements.

Other bodies should work if they advertise `SetEventMode`/`GetEvent`; reports and
JSON dumps from other models are welcome (open an issue).

## Credits & references

- [RCount Desktop](https://github.com/WhiteAvocad0/rcount) (MIT) — the read-only
  shutter-count workflow and WPD transport this project reproduces.
- [WpdMtp](https://github.com/kon0524/WpdMtp) (MIT) — working WPD MTP
  pass-through reference (VT_UINT parameter detail).
- [libgphoto2 `ptp.h`](https://github.com/gphoto/libgphoto2) — Canon EOS
  operation/property codes.
- [DIRE Studio ShutterCount tech specs](https://www.direstudio.com/shuttercount/tech-specs/)
  — per-model certification, including which bodies report in 1000 increments.
- [shutter-check-canon](https://github.com/fedoroff-aa/shutter-check-canon) —
  the factory service-script SD-card method (EOS R series).

## License

MIT — see [LICENSE](LICENSE). Third-party notices:
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
