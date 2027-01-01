"""Optional Docker build step for the pinned Camoucat Firefox adapter."""
import hashlib
import io
from pathlib import Path
import struct
import zipfile


MODULE = 'modules/juggler/TargetRegistry.js'
EXPECTED = '3ab2c496832b843c86cc6a05d81779fdee2c7394e6fda3c856463e5d2f28df5c'

# Only the first page of a new non-default context is eligible. Do not
# adopt a popup, an arbitrary recent window, or a previous tab's principal.
OPEN = """
    const shareWindow = !this._lastWindowQuits && browserContext.userContextId > 0 &&
        !browserContext.pages.size && Services.prefs.getBoolPref('bypassarr.reuseWindow', false);
    let windowIndex = 0;
    if (shareWindow && Services.prefs.getBoolPref('bypassarr.shareBrowser', false)) {
      const scripts = browserContext.crossProcessCookie.initScripts;
      const labels = scripts.filter(({script}) => script.includes('/*BypassarrWindow:'));
      if (labels.length !== 1)
        throw new Error('Missing or ambiguous Firefox slot label');
      const value = labels[0].script;
      if (value.includes('/*BypassarrWindow:1*/'))
        windowIndex = 1;
      else if (!value.includes('/*BypassarrWindow:0*/'))
        throw new Error('Invalid Firefox slot label');
    }
    this._warmWindows ??= [];
    // New contexts still get new tabs. Periodically retire the native hosts
    // to release window-owned state. Offset the two slots by half a cycle
    // to avoid preparing both windows at the same time.
    this._windowOpens ??= [25, 150];
    const rotate = shareWindow && Services.prefs.getBoolPref('bypassarr.shareBrowser', false)
        && ++this._windowOpens[windowIndex] % 250 === 0;
    const host = shareWindow && !rotate && this._warmWindows[windowIndex]?.deref();
    let browser;
    if (host && !host.closed && host.gBrowser && !host.gBrowser.selectedTab?.closing) {
      const userContextId = browserContext.userContextId;
      const tab = host.gBrowser.addWebTab('about:blank', {
        userContextId, skipAnimation: true, allowInheritPrincipal: false,
        triggeringPrincipal: Services.scriptSecurityManager.createNullPrincipal({userContextId})
      });
      browser = tab.linkedBrowser;
      const registered = this._browserToTarget.get(browser);
      if (tab.userContextId !== userContextId || browser.browsingContext.opener ||
          !registered || !browserContext.pages.has(registered)) {
        host.gBrowser.removeTab(tab, {skipPermitUnload: true});
        throw new Error('Unexpected Firefox tab ownership');
      }
      host.gBrowser.selectedTab = tab;
    } else {
"""
CLOSE = """
    browser = window.gBrowser.browsers[0];
    if (shareWindow)
      this._warmWindows[windowIndex] = new WeakRef(window);
    }
"""


def adapt(source):
    if hashlib.sha256(source).hexdigest() != EXPECTED:
        raise ValueError('Unrecognized Firefox TargetRegistry, rebuild without window reuse')
    # Keep normal Firefox GC. In shared mode request one pressure pass
    # at a time so both windows don't stall through a full trim sequence.
    text = source.decode().replace(
        'if (++closedPageCount % 10 !== 0 || minimizingMemory)',
        """if (Services.prefs.getBoolPref('bypassarr.shareBrowser', false)) {
    if (++closedPageCount % 40 === 0)
      Services.obs.notifyObservers(null, 'memory-pressure', 'heap-minimize');
    return;
  }
  if (++closedPageCount % 10 !== 0 || minimizingMemory)""", 1)
    # The pinned module publishes scripts and bindings for child processes
    # under unique IDs. Dropping the registry maps alone leaves these records
    # in the parent. Delete only the departing owner's keys. Firefox batches
    # propagation, and the next new page/context already calls flush().
    for anchor, key in (
        ('this._registry._browserIdToTarget.delete(this._linkedBrowser.browsingContext.browserId);',
         "'juggler:page-cookie-' + this._linkedBrowser.browsingContext.browserId"),
        ('this._registry._userContextIdToBrowserContext.delete(this.userContextId);',
         "'juggler:context-cookie-' + this.userContextId"),
    ):
        if text.count(anchor) != 1 or f'sharedData.set({key},' not in text:
            raise ValueError('Unexpected Firefox shared data lifecycle')
        text = text.replace(anchor, anchor + f'\n    Services.ppmm.sharedData.delete({key});')
    start = text.index('    const features =', text.index('async _newPageInternal('))
    end = text.index('    const browser = window.gBrowser.browsers[0];', start)
    tail = text.index('    let target = this._browserToTarget.get(browser);', end)
    return (text[:start] + OPEN + text[start:end] + CLOSE + text[tail:]).encode()


def build(archive):
    # Mozilla optimized ZIPs store the central directory before file data.
    # Give ZipFile a conventional directory at the end with the same offsets.
    raw = archive.read_bytes()
    marker, _, _, _, count, size, pos, comment = struct.unpack('<4s4H2IH', raw[-22:])
    if marker != b'PK\x05\x06' or comment or pos != 4 or raw[4:8] != b'PK\x01\x02':
        raise ValueError('Unexpected Firefox archive layout')
    source = io.BytesIO(raw[:-22] + raw[pos:pos+size] + raw[-22:-6]
                        + struct.pack('<I', len(raw)-22) + raw[-2:])
    output = archive.with_suffix('.new')
    with zipfile.ZipFile(source) as original, zipfile.ZipFile(output, 'w') as dest:
        if len(original.infolist()) != count or original.namelist().count(MODULE) != 1:
            raise ValueError('Unexpected Firefox module list')
        patched = adapt(original.read(MODULE))
        for entry in original.infolist():
            data = patched if entry.filename == MODULE else original.read(entry)
            dest.writestr(entry, data)
    with zipfile.ZipFile(output) as check:
        if check.testzip() is not None or check.read(MODULE) != patched:
            raise ValueError('Invalid output archive')
    output.replace(archive)


if __name__ == '__main__':
    archive, = Path('/home/flaresolverr/.cache/camoucat/browsers/official').glob('*/omni.ja')
    build(archive)
