[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$WifiSsid,
    [Parameter(Mandatory = $true)]
    [System.Security.SecureString]$WifiPassword,
    [System.Security.SecureString]$UserPassword,
    [Parameter(Mandatory = $true)]
    [ipaddress]$IpAddress,
    [ValidateRange(1, 32)]
    [int]$PrefixLength = 23,
    [Parameter(Mandatory = $true)]
    [ipaddress]$Gateway,
    [string]$Hostname = 'tecnohead-lavabo',
    [string]$DisplayName = 'Áudio lavabo',
    [string]$Timezone = 'America/Sao_Paulo',
    [string]$PiOsUrl = 'https://downloads.raspberrypi.com/raspios_lite_arm64/images/raspios_lite_arm64-2026-12-01/2026-12-01-raspios-trixie-arm64-lite.img.xz',
    [string]$PiOsSha256 = '5823c1617a3a7e352574ff671e3da521156014f044269fb08bd2d0cc4d4b64d5'
)

$ErrorActionPreference = 'Stop'
$ScriptRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$ArtifactRoot = Join-Path $ScriptRoot 'artifacts'
$WorkRoot = Join-Path $ArtifactRoot 'work'
$BaseXz = Join-Path $ArtifactRoot 'raspios-lite-arm64-base.img.xz'
$BaseImg = Join-Path $WorkRoot 'raspios-lite-arm64-base.img'
$OutputXz = Join-Path $ArtifactRoot 'tecnohead-audio-lavabo-pi3bplus.img.xz'

New-Item -ItemType Directory -Force -Path $ArtifactRoot, $WorkRoot | Out-Null

function ConvertFrom-SecureStringPlain {
    param([System.Security.SecureString]$Value)
    $ptr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($Value)
    try { return [Runtime.InteropServices.Marshal]::PtrToStringBSTR($ptr) }
    finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($ptr) }
}

function ConvertTo-Base64Utf8 {
    param([string]$Value)
    return [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($Value))
}

function ConvertTo-YamlSingleQuoted {
    param([string]$Value)
    return [string]::Concat("'", $Value.Replace("'", "''"), "'")
}

function Replace-Token {
    param([string]$Text, [string]$Token, [string]$Value)
    return $Text.Replace($Token, $Value)
}

function Assert-Sha256 {
    param([string]$Path, [string]$Expected)
    $actual = (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($actual -ne $Expected.ToLowerInvariant()) {
        throw "SHA-256 inesperado no arquivo: $actual"
    }
}

if (!(Test-Path -LiteralPath $BaseXz)) {
    Invoke-WebRequest -Uri $PiOsUrl -OutFile $BaseXz -UseBasicParsing
}
Assert-Sha256 -Path $BaseXz -Expected $PiOsSha256

$passwordPlain = ConvertFrom-SecureStringPlain $WifiPassword
$userPasswordPlain = $null
if ($UserPassword) {
    $userPasswordPlain = ConvertFrom-SecureStringPlain $UserPassword
} else {
    # Keep the image fully unattended when no separate console password is
    # supplied. The operator can change it later with passwd.
    $userPasswordPlain = $passwordPlain
}
try {
    if (Test-Path -LiteralPath $BaseImg) { Remove-Item -LiteralPath $BaseImg -Force }
    $xzDecompress = @'
import lzma
from pathlib import Path
source = Path(r"BASE_XZ")
destination = Path(r"BASE_IMG")
with lzma.open(source, "rb") as input_file, destination.open("wb") as output_file:
    while True:
        block = input_file.read(8 * 1024 * 1024)
        if not block:
            break
        output_file.write(block)
'@
    $xzDecompress = $xzDecompress.Replace('BASE_XZ', $BaseXz.Replace('\', '/')).Replace('BASE_IMG', $BaseImg.Replace('\', '/'))
    python -c $xzDecompress

    $tokenBytes = [byte[]]::new(32)
    [Security.Cryptography.RandomNumberGenerator]::Fill($tokenBytes)
    $controlToken = [Convert]::ToBase64String($tokenBytes).Replace('=', '')
    $agentConfig = [ordered]@{
        display_name = $DisplayName
        source_playlist_url = ''
        source_token = ''
        bind_address = '0.0.0.0'
        http_port = 8765
        control_token = $controlToken
        library_dir = '/var/lib/tecnohead-audio-player/library'
        state_dir = '/var/lib/tecnohead-audio-player/state'
        mpv_socket = '/run/tecnohead-audio-player/mpv.sock'
        mpv_log = '/var/log/tecnohead-audio-player/mpv.log'
        audio_device = 'auto'
        volume_percent = 60
        autoplay = $false
        control_mode = 'home_assistant'
        window_start = '05:30'
        window_end = '21:30'
        timezone = $Timezone
        sync_interval_minutes = 360
        sync_on_start = $true
    } | ConvertTo-Json -Depth 3 -Compress

    $template = Get-Content -Raw -LiteralPath (Join-Path $ScriptRoot 'firstboot\firstrun.sh.in')
    $template = Replace-Token $template '@WIFI_SSID_B64@' (ConvertTo-Base64Utf8 $WifiSsid)
    $template = Replace-Token $template '@WIFI_PASSWORD_B64@' (ConvertTo-Base64Utf8 $passwordPlain)
    $template = Replace-Token $template '@STATIC_IP@' $IpAddress.IPAddressToString
    $template = Replace-Token $template '@PREFIX_LENGTH@' $PrefixLength
    $template = Replace-Token $template '@GATEWAY@' $Gateway.IPAddressToString
    $template = Replace-Token $template '@HOSTNAME@' $Hostname
    $template = Replace-Token $template '@DISPLAY_NAME_B64@' (ConvertTo-Base64Utf8 $DisplayName)
    $template = Replace-Token $template '@TIMEZONE@' $Timezone
    $template = Replace-Token $template '@AGENT_CONFIG_B64@' (ConvertTo-Base64Utf8 $agentConfig)
    $templatePath = Join-Path $WorkRoot 'firstrun.sh'
    [IO.File]::WriteAllText($templatePath, $template, [Text.UTF8Encoding]::new($false))

    # Raspberry Pi OS Trixie no longer consumes the legacy firstrun.sh
    # customisation path. Its first boot uses cloud-init and reads these
    # three files from the FAT boot partition. The password is written only
    # to the ignored local image workspace, never to the repository or the
    # public manifest.
    $yamlSsid = ConvertTo-YamlSingleQuoted $WifiSsid
    $yamlPassword = ConvertTo-YamlSingleQuoted $passwordPlain
    $yamlUserCredential = ConvertTo-YamlSingleQuoted ("tecnohead:" + $userPasswordPlain)
    $yamlHostname = ConvertTo-YamlSingleQuoted $Hostname
    $yamlTimezone = ConvertTo-YamlSingleQuoted $Timezone
    $metaData = @"
instance-id: tecnohead-audio-lavabo
local-hostname: $yamlHostname
dsmode: local
"@
    $networkConfig = @"
network:
  version: 2
  renderer: NetworkManager
  wifis:
    wlan0:
      dhcp4: false
      dhcp6: false
      addresses:
        - $($IpAddress.IPAddressToString)/$PrefixLength
      routes:
        - to: default
          via: $($Gateway.IPAddressToString)
      nameservers:
        addresses:
          - $($Gateway.IPAddressToString)
      regulatory-domain: 'BR'
      access-points:
        $($yamlSsid):
          password: $yamlPassword
      optional: false
"@
    $userData = @"
#cloud-config
hostname: $yamlHostname
manage_etc_hosts: true
timezone: $yamlTimezone
user:
  name: tecnohead
  gecos: TecnoHead
  shell: /bin/bash
  groups: [audio, video, render, sudo]
  lock_passwd: false
chpasswd:
  expire: false
  list:
    - $yamlUserCredential
ssh_pwauth: true
packages:
  - openssh-server
runcmd:
  - [ systemctl, enable, --now, ssh.service ]
  - [ bash, /boot/firmware/firstrun.sh ]
"@
    $metaDataPath = Join-Path $WorkRoot 'meta-data'
    $networkConfigPath = Join-Path $WorkRoot 'network-config'
    $userDataPath = Join-Path $WorkRoot 'user-data'
    [IO.File]::WriteAllText($metaDataPath, $metaData.TrimStart(), [Text.UTF8Encoding]::new($false))
    [IO.File]::WriteAllText($networkConfigPath, $networkConfig.TrimStart(), [Text.UTF8Encoding]::new($false))
    [IO.File]::WriteAllText($userDataPath, $userData.TrimStart(), [Text.UTF8Encoding]::new($false))

    $bundleRoot = Join-Path $WorkRoot 'tecnohead'
    if (Test-Path -LiteralPath $bundleRoot) { Remove-Item -LiteralPath $bundleRoot -Recurse -Force }
    New-Item -ItemType Directory -Force -Path $bundleRoot, (Join-Path $bundleRoot 'systemd') | Out-Null
    Copy-Item -LiteralPath $templatePath -Destination (Join-Path $bundleRoot 'firstrun.sh')
    Copy-Item -LiteralPath (Join-Path $ScriptRoot 'agent\tecnohead_player.py') -Destination $bundleRoot
    Copy-Item -Path (Join-Path $ScriptRoot 'systemd\*') -Destination (Join-Path $bundleRoot 'systemd')
    $bundleArchive = Join-Path $WorkRoot 'tecnohead.tgz'
    $archivePy = @'
import tarfile
from pathlib import Path
archive = Path(r"ARCHIVE")
root = Path(r"BUNDLE")
with tarfile.open(archive, "w:gz") as output:
    for path in root.rglob("*"):
        if path.is_file():
            output.add(path, arcname=path.relative_to(root).as_posix())
'@
    $archivePy = $archivePy.Replace('ARCHIVE', $bundleArchive.Replace('\', '/')).Replace('BUNDLE', $bundleRoot.Replace('\', '/'))
    python -c $archivePy

    $manifest = [ordered]@{
        product = 'TecnoHead Áudio Local — Áudio lavabo'
        target = 'Raspberry Pi 3B+ (arm64)'
        base_image_sha256 = $PiOsSha256.ToLowerInvariant()
        wifi_ssid = $WifiSsid
        static_ip = "$($IpAddress.IPAddressToString)/$PrefixLength"
        gateway = $Gateway.IPAddressToString
        hostname = $Hostname
        generated_at = (Get-Date).ToUniversalTime().ToString('o')
        first_boot_installer = 'instala NQPTP, Shairport Sync AirPlay 2, mpv e agente TecnoHead'
        note = 'A senha Wi-Fi está somente no script local desta imagem e não é registrada neste manifesto.'
    } | ConvertTo-Json -Depth 3
    [IO.File]::WriteAllText((Join-Path $ArtifactRoot 'tecnohead-audio-lavabo-manifest.json'), $manifest, [Text.UTF8Encoding]::new($false))

    $bootFiles = [ordered]@{
        files = @(
            [ordered]@{ path = 'firstrun.sh'; source = $templatePath },
            [ordered]@{ path = 'tecnohea.tgz'; source = $bundleArchive },
            [ordered]@{ path = 'meta-data'; source = $metaDataPath },
            [ordered]@{ path = 'network-config'; source = $networkConfigPath },
            [ordered]@{ path = 'user-data'; source = $userDataPath }
        )
    } | ConvertTo-Json -Depth 4
    $bootFilesPath = Join-Path $WorkRoot 'boot-files.json'
    [IO.File]::WriteAllText($bootFilesPath, $bootFiles, [Text.UTF8Encoding]::new($false))
    python (Join-Path $ScriptRoot 'tools\inject_boot_partition.py') $BaseImg $bootFilesPath (Join-Path $WorkRoot 'boot-injection.json')
    $injection = Get-Content -Raw -LiteralPath (Join-Path $WorkRoot 'boot-injection.json') | ConvertFrom-Json
    if (!$injection.success) { throw "injeção na partição boot falhou: $($injection.error)" }

    if (Test-Path -LiteralPath $OutputXz) { Remove-Item -LiteralPath $OutputXz -Force }
    $xzCompress = @'
import lzma
from pathlib import Path
source = Path(r"BASE_IMG")
destination = Path(r"OUTPUT_XZ")
with source.open("rb") as input_file, lzma.open(destination, "wb", preset=6) as output_file:
    while True:
        block = input_file.read(8 * 1024 * 1024)
        if not block:
            break
        output_file.write(block)
'@
    $xzCompress = $xzCompress.Replace('BASE_IMG', $BaseImg.Replace('\', '/')).Replace('OUTPUT_XZ', $OutputXz.Replace('\', '/'))
    python -c $xzCompress
    Get-FileHash -LiteralPath $OutputXz -Algorithm SHA256
    Write-Host "Imagem criada: $OutputXz"
    Get-Item -LiteralPath $OutputXz | Select-Object FullName, Length, LastWriteTime
}
finally {
    $passwordPlain = $null
    $userPasswordPlain = $null
    Remove-Variable passwordPlain -ErrorAction SilentlyContinue
    Remove-Variable userPasswordPlain -ErrorAction SilentlyContinue
}
