# Host validation

Run from the repository root (also the VS Code `test: host software` task):

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\tests\host\run_host_tests.ps1
```

Runs **7 independent suites** (2 source contracts + 5 behavioral suites); exit code is `1` if any suite fails. Use `-Suite contracts` or `-Suite behavior` for a focused run, or pass `-Verbose` to contract scripts for individual assertion names.

Pure-Python checks for `CDC-test.bat` run on Windows or macOS using only Python's standard library:

```text
cd tests/host
python -X utf8 -m unittest -b test_factory_station test_cdc_file
```

## Retained suites

| Suite | Boundary covered |
| --- | --- |
| `test_t2620_product_contract.ps1` | DIP/Flash/pin ownership, PE5/PA4/PA0 redlines, boot storage preservation, LRC/VCM config, dual-ACL topology, pinned `.a` SHA-256, factory reset vs. ordinary shutdown with USB online |
| `test_hogp_profile_contract.ps1` | HID GATT handles, 70-byte Report Map, security/encryption flags, CCC/Control Point boundary, peer-scoped bonded CCC |
| `test_record_format.py` | Real `rdx_record_format.c` + cJSON metadata, DAT recovery, space reserve, SN counter, short/empty cleanup, raw sequential write/resume |
| `test_file_lock.py` | Real `rdx_file_lock.c` authorization, VM persistence across reboot and unbind, stale list rejection, format-only clear |
| `test_keymap_factory_reset.py` | Real keymap protocol/A-B store (`0x07` + F13–F19 defaults, CRC, persistence, factory reset) and playback volume default reset |
| `test_factory_station.py` | `CDC-test.bat` station menu routing, protocol timeouts/unknown outcomes, identity/auth reporting, DUT control flow |
| `test_cdc_file.py` | `CDC-test.bat` CDF1 binary receiver, CRC/size/offset validation, cancellation, deferred verification, Opus export |

## Scope rule and dependencies

Keep host tests focused on **hardware/protocol redlines**, **data persistence/security**, and **shipped Python tools (`CDC-test.bat`)**. Do not add mocked RTOS/BLE/timer/HAL harnesses for SDK glue code; RF/HCI timing, RTOS concurrency, audio quality, sleep current, and physical SD/USB behavior must be verified on-device.

The three C behavioral suites require Python with `llvmlite` and JL `clang.exe` at `C:/JL/pi32/bin/clang.exe`. Failed C checks retain their generated source under `cache/host-test-failures/`. Keep PowerShell scripts ASCII or UTF-8 with BOM for PowerShell 5.1 compatibility.
