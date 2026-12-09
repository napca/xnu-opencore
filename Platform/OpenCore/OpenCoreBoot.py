"""opencore pack, boot, run, log: the EFI folder as the one image `fastboot boot` takes, started from RAM.

  boot.img = Android boot image ( gzip( OpenDuet + payload ) + the phone's device trees )
  payload  = XNUP: the loader, the kernel, the RAM disk (or Darwin's root), the identity, and boot-args

fastboot boot puts it in RAM; ABL starts OpenDuet as it would start Linux, with the phone's device tree. OpenDuet maps
the free memory, puts the payload where the loader looks, gives it a small UEFI and starts it; the loader starts the
kernel. No Mu-Silicium, nothing per phone, nothing written to the phone: a restart brings Android back.
"""
from __future__ import annotations

import time
from pathlib import Path

from Library import OcBootImageLib, OcDuetLib
from Library import OcConfigurationLib as C
from Library.OcAdbLib import HELP, Device

from .OpenCoreUi import Stop, say, yes


def payload_of(efi: Path, extra_args: list[str] | None = None, with_loader: bool = True) -> bytes:
    """The XNUP payload of the EFI folder (without the loader when the resident loader already runs)."""
    errors, _ = C.validate(efi)
    if errors:
        raise Stop('The EFI folder is not ready:\n  ' + '\n  '.join(errors))
    config = C.load(efi)
    kernel = config['Kernel']
    entries = ([('loader.efi', (efi / config['Booter']['Loader']['Path']).read_bytes())] if with_loader else []) + \
        [('kernel', (efi / kernel['Path']).read_bytes())]
    ramdisk = C.ramdisk_of(efi, config)
    boot_image = efi / kernel.get('BootImage', C.DARWIN_BOOT)
    if ramdisk is not None and ramdisk == efi / kernel['RootImage'] and boot_image.is_file():
        entries.append(('ramdisk', boot_image.read_bytes()))
        entries.append(('ramdisk1', ramdisk.read_bytes()))
    elif ramdisk is not None:
        entries.append(('ramdisk', ramdisk.read_bytes()))
    if ramdisk is not None and ramdisk == efi / kernel['RootImage'] and (efi / kernel['Identity']).is_file():
        entries.append(('identity', (efi / kernel['Identity']).read_bytes()))
    given = C.boot_args(config)
    if config['Misc']['Debug']['ReturnAfter']:
        given.append(f'loader_return_after={config["Misc"]["Debug"]["ReturnAfter"]}')
    arguments = C.arguments(given + (extra_args or []))
    if ramdisk is not None and not any(a.startswith('rd=') for a in arguments):
        arguments.append('rd=md0')
    return OcBootImageLib.payload(entries, ' '.join(arguments))


def image_of(efi: Path, payload_blob: bytes, out: Path) -> Path:
    config = C.load(efi)
    uefi = config['UEFI']
    fb_base, output = config['Booter']['Loader']['FramebufferBase'], uefi['Output']
    fb = (fb_base, output['Width'], output['Height'], output['Stride'] or output['Width']) \
        if fb_base and output['Width'] and output['Height'] else None
    try:
        dtb = efi / uefi['DeviceTree']
        image = OcDuetLib.boot_image((efi / uefi['Driver']).read_bytes(), payload_blob,
                                     dtb.read_bytes() if dtb.is_file() else b'', fb,
                                     config['Booter']['Fastboot']['HeaderVersion'], uefi['PayloadBase'])
    except OcDuetLib.DuetError as error:
        raise Stop(str(error))
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(image)
    return out


def pack(efi: Path, out: Path, extra_args: list[str] | None = None) -> Path:
    """The one image fastboot boot takes: the loader starts the kernel from it, once."""
    return image_of(efi, payload_of(efi, extra_args), out)


def pack_resident(efi: Path, out: Path) -> Path:
    """The loader alone, told to stay and take commands over USB (fastboot protocol): kernels are then sent to it and
    their logs fetched back, as HakiOS's ./bench does."""
    payload_of(efi)                                     # (the folder validated first, as for a boot)
    loader = (efi / C.load(efi)['Booter']['Loader']['Path']).read_bytes()
    return image_of(efi, OcBootImageLib.payload([('loader.efi', loader)], usb=True), out)


def logs_of(efi: Path) -> Path:
    return efi / C.load(efi)['Misc']['Debug']['Logs']


# --- the phone -------------------------------------------------------------------------------
def to_bootloader(device: Device, product: str):
    """The phone into its own bootloader (from Android if it is there), and only if it is this EFI's phone, unlocked."""
    state = device.state()
    if state == 'android':
        say('  restarting the phone into its bootloader')
        device.run('adb', ['reboot', 'bootloader'])
        # (a POCO X5 Pro took over a minute to show up in fastboot on a Mac)
        for _ in range(60):
            if device.state() == 'fastboot':
                break
            time.sleep(2)
        state = device.state()
    if state != 'fastboot':
        raise Stop(HELP.get(state, f'the phone is {state}, not in its bootloader'))
    said = device.getvar('product')
    if said != product:
        raise Stop(f'This phone says it is "{said}", the EFI is for "{product}": nothing was started')
    if device.getvar('unlocked') != 'yes':
        raise Stop('The bootloader is locked: fastboot boot needs it unlocked')


def fastboot(device: Device, args: list[str], timeout: int = 60, what: str = '') -> str:
    status, text = device.run('fastboot', args, timeout)
    if status or 'FAILED' in text:
        raise Stop(f'{what or "fastboot " + args[0]} failed:\n{text.strip()[-500:]}')
    return text


def boot(device: Device, efi: Path, ask, secs: int | None = None) -> int:
    """SECS: the kernel comes back to the loader after that many seconds, and the loader keeps both logs in the phone's
    logdump partition before it resets (opencore log reads them from Android)."""
    config = C.load(efi)
    extra = [f'loader_return_after={secs}', f'epoch={int(time.time())}'] if secs else []
    image = pack(efi, efi.parent / 'boot.img', extra)
    say(f'  {image} ({image.stat().st_size >> 20} MiB)')
    product = config['Booter']['Fastboot']['Product']
    if not yes(ask, f'Boot it on the {product} now, from RAM?'):
        say('Nothing was started.')
        return 0
    to_bootloader(device, product)
    fastboot(device, ['boot', str(image)], 120, 'fastboot boot')
    say('Sent. The phone runs from RAM: the loader\'s frame, then the kernel\'s log. A reboot brings Android back.')
    if secs:
        say(f'In about {secs} s the kernel comes back, the log goes to the logdump partition and the phone restarts; '
            'in Android, "opencore log" brings it here.')
    return 0


def wait_for_loader(device: Device, why: str):
    for _ in range(45):
        if device.state() == 'loader':
            return
        time.sleep(2)
    raise Stop(why)


def run_resident(device: Device, efi: Path, secs: int, log: Path) -> tuple[str, bool]:
    """The kernel through the resident loader for SECS, its log into LOG: (the loader's result, whether a log came)."""
    config = C.load(efi)
    resident = pack_resident(efi, log.parent / 'resident.img')
    payload = log.parent / 'run.payload'
    payload.write_bytes(payload_of(efi, [f'loader_return_after={secs}', f'epoch={int(time.time())}'], with_loader=False))
    to_bootloader(device, config['Booter']['Fastboot']['Product'])
    say('  starting the loader')
    fastboot(device, ['boot', str(resident)], 120, 'fastboot boot')
    wait_for_loader(device, 'The loader did not come up on USB: this UEFI may not give it a USB device (--via logdump, '
                            'root in Android). Hold power 15 s for Android.')
    said = device.getvar('board')
    name = config['PlatformInfo']['Phone']['Codename']
    if said and said != name:
        say(f'  warning: the loader took the phone for "{said}", not "{name}"')
    fastboot(device, ['stage', str(payload)], 300, 'sending the kernel')
    fastboot(device, ['oem', 'run'], 30, 'starting the kernel')
    say(f'  the kernel runs; it comes back in {secs} s')
    deadline, result = time.time() + secs + 120, ''
    while time.time() < deadline:
        result = device.getvar('result', 15)
        if result and 'running' not in result:
            break
        time.sleep(3)
    fetched = False
    try:
        fastboot(device, ['oem', 'log'], 30)
        fastboot(device, ['get_staged', str(log)], 120)
        log.write_bytes(log.read_bytes().replace(b'\0', b''))
        fetched = log.is_file() and log.stat().st_size > 0
    except Stop:
        pass
    device.run('fastboot', ['reboot'], 20)
    return result, fetched


def run(device: Device, efi: Path, ask, secs: int = 60) -> int:
    """The kernel run through the resident loader, and its log brought back: what the screen showed, as text."""
    product = C.load(efi)['Booter']['Fastboot']['Product']
    if not yes(ask, f'Run the kernel on the {product} for {secs} s from RAM and bring its log back?'):
        say('Nothing was started.')
        return 0
    logs = logs_of(efi)
    logs.mkdir(parents=True, exist_ok=True)
    log = logs / time.strftime('run-%Y%m%d-%H%M%S.log')
    result, fetched = run_resident(device, efi, secs, log)
    say(f'  result: {result or "no answer (the kernel hung, or the phone reset)"}')
    if not fetched:
        say('  no log came back')
        return 1
    lines = log.read_text(errors='replace').splitlines()
    say(f'  log: {log} ({len(lines)} lines); its end:\n')
    for line in lines[-25:]:
        say('    ' + line)
    say('\nThe phone was sent back to Android.')
    return 0


# --- logdump ---------------------------------------------------------------------------------
def fetch_logdump(device: Device) -> str:
    """The loader's and the kernel's log of the last run, as the loader kept them in the logdump partition. Read with
    root, read only."""
    blob = b''
    for where in ('/dev/block/by-name/logdump', '/dev/block/bootdevice/by-name/logdump'):
        blob = device.su_bytes(f'cat {where}', 300)
        if blob:
            break
    if not blob:
        raise Stop('The partition logdump could not be read: no root given, or no such partition')
    text = blob.split(b'\0\0\0\0', 1)[0].replace(b'\0', b'').decode('utf-8', 'replace')
    if not text.strip():
        raise Stop('logdump is empty: no run has kept its log there yet (opencore boot EFI --secs 60)')
    return text


def keep_log(text: str, out: Path, stem: str = 'logdump') -> Path:
    out.mkdir(parents=True, exist_ok=True)
    log = out / time.strftime(f'{stem}-%Y%m%d-%H%M%S.log')
    log.write_text(text)
    return log


def read_log(device: Device, out: Path, ask) -> int:
    if device.state() != 'android':
        raise Stop(HELP.get(device.state(), 'The log is read from the phone in Android'))
    if not yes(ask, 'Read the logdump partition with root (read only; the phone may ask to allow it)?'):
        say('Nothing was read.')
        return 0
    text = fetch_logdump(device)
    log = keep_log(text, out)
    lines = text.splitlines()
    say(f'  {log} ({len(lines)} lines); its end:\n')
    for line in lines[-30:]:
        say('    ' + line)
    return 0
