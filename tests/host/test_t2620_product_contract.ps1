#Requires -Version 5.1

[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'host_test_lib.ps1')

$RepoRoot = Get-HostTestRepoRoot
$Config = Read-RepoFile $RepoRoot 'SDK\apps\earphone\include\t2620_project_config.h'
$AppConfig = Read-RepoFile $RepoRoot 'SDK\apps\earphone\include\app_config.h'
$SdkConfigH = Read-RepoFile $RepoRoot 'SDK\apps\earphone\board\br28\sdk_config.h'
$SdkConfigC = Read-RepoFile $RepoRoot 'SDK\apps\earphone\board\br28\sdk_config.c'
$IoKey = Read-RepoFile $RepoRoot 'SDK\apps\earphone\board\iokey_config.c'
$BoardSdkConfig = Read-RepoFile $RepoRoot 'SDK\apps\earphone\board\sdk_board_config.c'
$DevManager = Read-RepoFile $RepoRoot 'SDK\apps\common\dev_manager\dev_manager.c'
$RdxAppConfig = Read-RepoFile $RepoRoot 'SDK\apps\common\third_party_profile\rdx_protocol\rdx_app_config.h'
$PeripheralPower = Read-RepoFile $RepoRoot 'SDK\apps\common\third_party_profile\rdx_protocol\rdx_peripheral_power.c'
$StackConfig = Read-RepoFile $RepoRoot 'SDK\apps\earphone\log_config\lib_btstack_config.c'
$Makefile = Read-RepoFile $RepoRoot 'SDK\Makefile'

$BoardJsonPath = Get-ChildItem -LiteralPath (Join-Path $RepoRoot 'src') -Filter '*.json' |
    Where-Object {
        Select-String -LiteralPath $_.FullName -SimpleMatch 'TCFG_IO_CFG_AT_POWER_ON' -Quiet
    } |
    Select-Object -First 1
if (-not $BoardJsonPath) {
    throw 'Board JSON containing TCFG_IO_CFG_AT_POWER_ON was not found'
}
$BoardJson = Get-Content -Raw -Encoding UTF8 -LiteralPath $BoardJsonPath.FullName

# 1. PRODUCT_CONFIG_OVERLAY
$overlayOk = $Config -match '(?m)^\s*#define\s+TCFG_DIP_SWITCH_POWER_ENABLE\s+1\b' -and
             $Config -match '(?m)^\s*#define\s+TCFG_DIP_SWITCH_POWER_IO\s+IO_PORTB_01\b' -and
             $AppConfig -match '#include\s+"sdk_config\.h"\s*\r?\n#include\s+"t2620_project_config\.h"' -and
             ($SdkConfigH + $SdkConfigC + $IoKey) -notmatch 'TCFG_DIP_SWITCH_POWER'
Assert-Contract 'PRODUCT_CONFIG_OVERLAY' $overlayOk `
    'DIP power ownership must stay in t2620_project_config.h right after sdk_config.h and out of generated board files'

# 2. FLASH_4M_LAYOUT
$flashLayoutOk = $Config -match '(?m)^\s*#define\s+CONFIG_FLASH_SIZE\s+0x400000\b' -and
                 $Config -match '(?m)^\s*#define\s+CONFIG_VM_ADDR\s+0x3FC000\b'
Assert-Contract 'FLASH_4M_LAYOUT' $flashLayoutOk `
    '4 MiB Flash size (0x400000) and VM base address (0x3FC000) must remain set in t2620_project_config.h'

# 3. T2620_AMP_SAFE_BOOT_AND_POWEROFF
$ampPowerOnJsonOk = $BoardJson -match '(?s)"defaultValue"\s*:\s*"IO_PORTE_05".*?"defaultValue"\s*:\s*"PORT_OUTPUT_LOW".*?"enableUuid"\s*:\s*"TCFG_IO_CFG_AT_POWER_ON"'
$ampGeneratedPowerOnOk = $SdkConfigC -match '(?s)g_io_cfg_at_poweron\s*\[\].*?\.gpio\s*=\s*IO_PORTE_05.*?\.mode\s*=\s*PORT_OUTPUT_LOW'
$ampGeneratedPowerOffOk = $SdkConfigC -match '(?s)g_io_cfg_at_poweroff\s*\[\].*?\.gpio\s*=\s*IO_PORTE_05.*?\.mode\s*=\s*PORT_OUTPUT_LOW'
$ampPinConflictOk = $RdxAppConfig -match '(?m)^\s*#define\s+RDX_WIFI_ENABLE\s+\(0\)' -and
                    $PeripheralPower -match '(?s)#if\s+TCFG_T2620_AMP_POWER_ENABLE\s*&&\s*RDX_WIFI_ENABLE.*?#error\s+"T2620 PE5 amplifier enable conflicts with the legacy RDX WiFi SPI CS assignment"'
Assert-Contract 'T2620_AMP_SAFE_BOOT_AND_POWEROFF' `
    ($ampPowerOnJsonOk -and $ampGeneratedPowerOnOk -and $ampGeneratedPowerOffOk -and $ampPinConflictOk) `
    'PE5 must be driven low on boot/power-off in board config and retain the compile-time WiFi SPI CS conflict guard'

# 4. T2620_PIN_OWNERSHIP
$rdxProtocolSources = Get-ChildItem -LiteralPath (Join-Path $RepoRoot 'SDK\apps\common\third_party_profile\rdx_protocol') -Recurse -File |
    Where-Object { $_.Extension -in '.c', '.h' } |
    ForEach-Object { Get-Content -Raw -Encoding UTF8 -LiteralPath $_.FullName }
$pinOwnershipOk = $Config -match '(?m)^\s*#define\s+TCFG_T2620_SHARED_VDD_IO\s+IO_PORTA_04\b' -and
                  $SdkConfigH -match '(?m)^\s*#define\s+TCFG_ADC0_BIAS_SEL\s+16\b' -and
                  $SdkConfigH -match '(?m)^\s*#define\s+TCFG_ADC3_BIAS_SEL\s+16\b' -and
                  ($rdxProtocolSources -join "`n") -notmatch '\bVDD_POWER_(PORT_IO|PORT|PIN)\b|\bIO_PORTA_00\b|\brdx_app_do_emmc_reset\b'
Assert-Contract 'T2620_PIN_OWNERSHIP' $pinOwnershipOk `
    'PA4 must own shared VDD and PA0 must remain under native ADC0/ADC3 MIC_LDO ownership without legacy RDX VDD overrides'

# 5. STORAGE_BOOT_PRESERVES_DATA
$bootPreserve = Get-SourceSlice $DevManager `
    '#if (TCFG_SD0_ENABLE && TCFG_T2620_STORAGE_PRESERVE_ON_BOOT)' `
    '#elif (TCFG_SD0_ENABLE && TCFG_SD0_FORMAT_ON_BOOT)'
$formatSafetyOk = $Config -match '(?m)^\s*#define\s+TCFG_T2620_STORAGE_PRESERVE_ON_BOOT\s+1\b' -and
                  $bootPreserve -notmatch 'f_format\(|syscfg_write\(|dev->fmnt\s*='
Assert-Contract 'STORAGE_BOOT_PRESERVES_DATA' $formatSafetyOk `
    'T2620 must preserve storage on boot and never auto-format or clear mount state in dev_manager.c'

# 6. LOWPOWER_LRC_CONFIG
$lowpowerLrcOk = $Config -match '(?m)^\s*#define\s+TCFG_T2620_LOWPOWER_LRC_ENABLE\s+1\b' -and
                 $Config -match '(?m)^\s*#define\s+TCFG_LOWPOWER_OSC_TYPE\s+OSC_TYPE_LRC\b' -and
                 $Config -match '(?s)#if\s+TCFG_T2620_IDLE_PROBE_ENABLE\b.*?#error\s+"T2620 idle probe is not supported' -and
                 $Config -match '(?s)#if\s+TCFG_T2620_CONN_PROBE_ENABLE\b.*?#error\s+"T2620 connection probe/latency gate is not supported'
Assert-Contract 'LOWPOWER_LRC_CONFIG' $lowpowerLrcOk `
    'Native LRC sleep clock must stay enabled with compile-time rejections for experimental idle/connection probes'

# 7. VCM_DETECT_ENABLED_AT_BOOT
$vcmDetectOk = $BoardSdkConfig -match '#define\s+VCM_DET_EN\(en\)\s+P33_CON_SET\(P3_ANA_CON2,\s*3,\s*1,\s*en\)' -and
               $BoardSdkConfig -match '(?s)void\s+board_init\s*\(\s*(?:void)?\s*\)\s*\{\s*board_power_init\(\);.*?VCM_DET_EN\(1\);'
Assert-Contract 'VCM_DETECT_ENABLED_AT_BOOT' $vcmDetectOk `
    'P33 VCM detection must be defined and enabled in board_init() after board_power_init()'

# 8. FIXED_DUAL_LINK_TOPOLOGY
$dualLinkOk = $StackConfig -match '(?s)#if\s*\(THIRD_PARTY_PROTOCOLS_SEL\s*&\s*RDX_EN\)(?:(?!#else).)*?const\s+int\s+config_le_hci_connection_num\s*=\s*2\b' -and
              $StackConfig -match '(?m)^\s*const\s+int\s+config_le_gatt_server_num\s*=\s*1\b' -and
              $StackConfig -match '(?m)^\s*const\s+int\s+config_le_gatt_client_num\s*=\s*0\b'
Assert-Contract 'FIXED_DUAL_LINK_TOPOLOGY' $dualLinkOk `
    'RDX + HOGP build must reserve 2 LE Peripheral connections, 1 GATT server, and 0 GATT clients'

# 9. PREBUILT_ARCHIVE_PINS
$expectedHashes = [ordered]@{
    'SDK\apps\common\third_party_profile\rdx_protocol\librdxApp.a'         = '4289EC0F6D923EC9337A5DBE57F8D720BCC4946601B7D8393F9E2878B16F5C7D'
    'SDK\apps\common\third_party_profile\rdx_protocol\librdxApp_patched.a' = '9E3CC6CDA8BA4A9ECE7CC7137AD30561CA90CC25EC7ABDF630865F800FA6404D'
    'SDK\cpu\br28\liba\btstack.a'                                          = '3C11AA984EE4153A1ECF80AF1EF7CA0CF7C0B1B9F9B673BE8EA9312E14D5215C'
    'SDK\cpu\br28\liba\btctrler.a'                                         = '5993513EEC938D442C1B7B8D5D77F7469E820201E3B5A4AB47EA035A4C764872'
}
$archivePinsOk = $Makefile -match '(?m)^\s*apps/common/third_party_profile/rdx_protocol/librdxApp_patched\.a\s*\\\s*$' -and
                 $Makefile -notmatch '(?m)^\s*apps/common/third_party_profile/rdx_protocol/librdxApp\.a\s*\\\s*$'
foreach ($entry in $expectedHashes.GetEnumerator()) {
    $archivePath = Join-Path $RepoRoot $entry.Key
    if (-not (Test-Path -LiteralPath $archivePath)) {
        $archivePinsOk = $false
        break
    }
    $actualHash = (Get-FileHash -Algorithm SHA256 -LiteralPath $archivePath).Hash.ToUpperInvariant()
    if ($actualHash -ne $entry.Value) {
        $archivePinsOk = $false
        break
    }
}
Assert-Contract 'PREBUILT_ARCHIVE_PINS' $archivePinsOk `
    'SDK Makefile must link librdxApp_patched.a and all pinned prebuilt archives must match their audited SHA-256 hashes'

$Poweroff = Read-RepoFile $RepoRoot 'SDK\apps\earphone\mode\bt\poweroff.c'
$RdxApp = Read-RepoFile $RepoRoot 'SDK\apps\common\third_party_profile\rdx_protocol\rdx_app.c'
$sharedPoweroff = Get-SourceSlice $Poweroff 'static void begin_soft_poweroff(' 'void sys_enter_soft_poweroff('
$factoryResetOk = $RdxApp -match '(?s)\bvoid rdx_app_reset_delay_cb\([^)]*\)\s*\{[^{}]*\bsys_enter_factory_reset\(\);\s*\}' -and
                  $Poweroff -match '(?s)\bvoid sys_enter_factory_reset\(void\)\s*\{[^{}]*\bbegin_soft_poweroff\(POWEROFF_RESET\);\s*\}' -and
                  $Poweroff -match '(?s)\bvoid sys_enter_soft_poweroff\([^)]*\)\s*\{[^{}]*usb_otg_online\(0\);[^{}]*if\s*\(otg_status == SLAVE_MODE && get_power_on_status\(\)\)\s*\{\s*return;\s*\}\s*#endif\s*begin_soft_poweroff\(reason\);' -and
                  $sharedPoweroff -notmatch '\busb_otg_online\s*\(' -and
                  (Test-TokensInOrder $sharedPoweroff @('if (app_var.goto_poweroff_flag)', 'usb_factory_shutdown();', 'USER_CTRL_POWER_OFF', 'wait_exit_btstack_flag'))
Assert-Contract 'FACTORY_RESET_WITH_USB' $factoryResetOk `
    'Committed factory resets must reach controlled reset; ordinary requests must still honor the USB slave + DIP ON veto'

Write-Host 'T2620 product contracts passed.'
