// Keep the server's JSON representation while editing one argument or installer at a time.
const argsInput = document.querySelector('[name="args"]');
const prereqInput = document.querySelector('[name="prerequisites"]');

function element(tag, text) {
  const node = document.createElement(tag);
  if (text) node.textContent = text;
  return node;
}
function addButton(text, action) {
  const node = element('button', text);
  node.type = 'button';
  node.className = 'secondary';
  node.addEventListener('click', action);
  return node;
}
function editor(input, title) {
  const section = element('fieldset');
  section.className = 'option-editor';
  section.append(element('legend', title));
  const original = input.closest('label');
  original.after(section);
  original.hidden = true;
  return section;
}
function argumentsEditor(section, values, changed) {
  const list = element('div');
  function row(value, focus) {
    const group = element('div');
    group.className = 'arg-row';
    const input = element('input');
    input.value = value;
    input.setAttribute('aria-label', 'Argument');
    input.addEventListener('input', changed);
    group.append(input, addButton('Remove', () => { group.remove(); changed(); }));
    list.append(group);
    if (focus) { input.focus(); changed(); }
  }
  values.forEach(value => row(value, false));
  section.append(list, addButton('Add argument', () => row('', true)));
  return () => Array.from(list.querySelectorAll('input'), node => node.value);
}

const getArgs = argumentsEditor(editor(argsInput, 'Launch arguments'), JSON.parse(argsInput.value),
  () => { argsInput.value = JSON.stringify(getArgs()); });
const prerequisites = editor(prereqInput, 'Prerequisite installers');
const rows = element('div');
prerequisites.append(rows);
const entries = new Map();
function updatePrerequisites() {
  prereqInput.value = JSON.stringify(Array.from(entries.values(), read => read()));
}
function addPrerequisite(data, focus) {
  const block = element('div');
  block.className = 'installer-row';
  const name = element('label', 'Installer path');
  const exe = element('input');
  exe.required = true;
  exe.placeholder = 'redist/setup.exe';
  exe.value = data.exe;
  exe.addEventListener('input', updatePrerequisites);
  name.append(exe);
  block.append(name);
  const getOptions = argumentsEditor(block, data.args || [], updatePrerequisites);
  block.append(addButton('Remove installer', () => {
    entries.delete(block);
    block.remove();
    updatePrerequisites();
  }));
  rows.append(block);
  entries.set(block, () => ({exe: exe.value, args: getOptions()}));
  if (focus) { exe.focus(); updatePrerequisites(); }
}
JSON.parse(prereqInput.value).forEach(data => addPrerequisite(data, false));
prerequisites.append(addButton('Add installer', () => addPrerequisite({exe: ''}, true)));

const runtime = document.querySelector('#runtime');
const executable = document.querySelector('#game-exe');
const runtimeHint = document.querySelector('#runtime-hint');
function showLaunchMethod() {
  const standard = runtime.value === 'windows';
  executable.hidden = !standard;
  executable.querySelector('input').required = standard;
  runtimeHint.hidden = standard;
  runtimeHint.textContent = runtime.value === 'longshot'
    ? 'Use a folder with one supported .nup or .nx file, or one romfs/exefs dump. Longshot builds on each client.'
    : 'Use your Bloodborne CUSA03173 v1.09 game folder containing eboot.bin. The client installs Lantern Engine for its platform.';
}
runtime.addEventListener('change', showLaunchMethod);
showLaunchMethod();

const form = runtime.form;
const fields = form.elements;
const lookup = document.querySelector('#lookup');
const dialog = document.querySelector('#file-dialog');
const list = document.querySelector('#file-list');
const fileStatus = document.querySelector('#file-status');
const parent = document.querySelector('#parent');
const chooseFolder = document.querySelector('#choose-folder');
let browsingArchives = false;
let importing = false;
let currentPath = '';
let pinnedFolder = '';
let browseRequest = 0;

async function browse(path) {
  const requestId = ++browseRequest;
  currentPath = path;
  document.querySelector('#browser-path').textContent = [browsingArchives ? 'Server archives' : fields.root.selectedOptions[0].text, path].filter(Boolean).join(' / ');
  list.replaceChildren();
  parent.disabled = !path;
  chooseFolder.disabled = true;
  fileStatus.textContent = 'Loading…';
  try {
    const response = await fetch('/editor/files?' + new URLSearchParams({root: fields.root.value, path, source: browsingArchives ? 'archives' : 'library'}));
    if (!response.ok) throw new Error();
    const entries = await response.json();
    if (requestId !== browseRequest) return;
    chooseFolder.disabled = !path || browsingArchives;
    fileStatus.textContent = '';
    for (const entry of entries) {
      const full = [path, entry.name].filter(Boolean).join('/');
      if (entry.directory) {
        list.append(addButton('▸ ' + entry.name, () => browse(full)));
      } else if (browsingArchives) {
        list.append(addButton(entry.name, () => {
          dialog.close();
          loadArchive(entry.name, () => Promise.resolve('server:' + full));
        }));
      } else if (runtime.value === 'windows' && path) {
        list.append(addButton(entry.name, () => {
          const base = pinnedFolder && (path === pinnedFolder || path.startsWith(pinnedFolder + '/')) ? pinnedFolder : path;
          if (fields.archive?.value) clearArchive();
          fields.folder.value = base;
          fields.exe.value = full.slice(base.length + 1);
          suggestTitle(base, fields.exe.value);
          dialog.close();
        }));
      }
    }
    if (!list.children.length) fileStatus.textContent = 'No matching files or folders here.';
  } catch {
    if (requestId === browseRequest) fileStatus.textContent = 'Cannot read this folder. Check its permissions or go up one folder.';
  }
}
function cleanTitle(filename) {
  return filename.replace(/\.exe$/i, '')
    .replace(/[-_.\s]+(?:steamrip(?:\.com)?|fitgirl(?:[ -]repacks)?|gog|tenoke)\b.*$/i, '')
    .replace(/[-_.\s(\[]+(?:v\d+\.\d+|build[-_.\s]*\d+|win(?:32|64)(?:-shipping)?|x(?:86|64))\b.*$/i, '')
    .replace(/([a-z])([A-Z])/g, '$1 $2').replace(/[._-]+/g, ' ').replace(/\s+/g, ' ').trim();
}
function titleKey(title) {
  return title.normalize('NFKD').toLowerCase().replace(/[^\p{L}\p{N}]/gu, '');
}
let automatic = Boolean(fields.archive);
let suggestedTerms = '';
function resetSuggestion() {
  if (!automatic) return;
  ++lookupRequest;
  suggestedTerms = '';
  fields.selection.value = fields.description.value = fields.name.value = lookup.value = '';
  clearArt.hidden = true;
  matches.replaceChildren();
  preview.textContent = 'Select a game to import its original Steam artwork.';
  publish.disabled = false;
  updateGridLink();
}
function suggestTitle(path, exe = '') {
  if (!automatic) return;
  const folders = path.split(/[\\/]/).reverse();
  const programParts = exe.split(/[\\/]/).reverse();
  const terms = [...new Set([folders[0], ...programParts, ...folders.slice(1)].map(cleanTitle))]
    .filter(term => term.length >= 2 && titleKey(term) && !/^(?:game|games|bin(?:aries)?|win(?:32|64)|launcher|setup|download[s]?|archive|release|shipping|x64|x86)$/i.test(term)).slice(0, 2);
  if (suggestedTerms === JSON.stringify(terms)) return;
  resetSuggestion();
  suggestedTerms = JSON.stringify(terms);
  if (!terms.length) return;
  fields.name.value = lookup.value = terms[0];
  updateGridLink();
  searchGames(terms);
}
document.querySelector('#browse').onclick = () => {
  browsingArchives = false;
  chooseFolder.hidden = false;
  pinnedFolder = fields.archive?.value ? '' : fields.folder.value;
  dialog.showModal();
  browse(pinnedFolder);
};
document.querySelector('#close-files').onclick = () => dialog.close();
parent.onclick = () => browse(currentPath.split('/').slice(0, -1).join('/'));
chooseFolder.onclick = () => {
  if (fields.folder.value !== currentPath) fields.exe.value = '';
  fields.folder.value = pinnedFolder = currentPath;
  suggestTitle(currentPath);
  if (runtime.value === 'windows') fileStatus.textContent = 'Game folder selected. Choose the executable here or in a subfolder.';
  else dialog.close();
};
fields.root.onchange = () => { fields.folder.value = ''; fields.exe.value = ''; resetSuggestion(); };
for (const input of [fields.folder, fields.exe]) {
  input.addEventListener('change', () => suggestTitle(fields.folder.value, fields.exe.value));
}
const matches = document.querySelector('#matches');
const preview = document.querySelector('#art-preview');
const clearArt = document.querySelector('#clear-art');
const publish = document.querySelector('#publish');
let lookupRequest = 0;
function isGameLink() {
  return /^(?:https?:\/\/|(?:www\.)?(?:steamdb\.info|steamgriddb\.com|store\.steampowered\.com)\/)/i.test(lookup.value.trim());
}
function updateGridLink() {
  const term = lookup.value.trim();
  document.querySelector('#grid-search').href = term && !term.includes('://')
    ? 'https://www.steamgriddb.com/search/grids?term=' + encodeURIComponent(term)
    : 'https://www.steamgriddb.com/';
}
function takeManualControl() {
  automatic = false;
  ++lookupRequest;
  publish.disabled = false;
}
for (const input of [fields.name, fields.description]) {
  input.addEventListener('input', () => {
    if (automatic) {
      takeManualControl();
      matches.replaceChildren();
    }
  });
}
lookup.addEventListener('input', event => {
  takeManualControl();
  matches.replaceChildren();
  updateGridLink();
  if (event.inputType === 'insertFromPaste' && isGameLink()) searchGames();
});
clearArt.onclick = () => {
  takeManualControl();
  fields.selection.value = '';
  preview.textContent = 'Select a search result to import the original Steam artwork.';
  matches.replaceChildren();
  clearArt.hidden = true;
};
async function selectGame(item, inferred = false) {
  if (!inferred) automatic = false;
  const id = ++lookupRequest;
  publish.disabled = true;
  matches.textContent = item.grid ? 'Fetching artwork from SteamGridDB…' : 'Fetching original Steam artwork…';
  try {
    const response = await fetch('/editor/import/' + (item.grid ? 'grid/' + item.grid : item.id), {method: 'POST', body: new URLSearchParams({csrf: fields.csrf.value})});
    const game = await response.json();
    if (!response.ok) throw new Error(game.error);
    if (id !== lookupRequest) return;
    fields.name.value = game.name;
    if (game.description || !item.grid) fields.description.value = game.description;
    fields.selection.value = game.selection;
    const slots = Object.entries(game.art);
    preview.replaceChildren(element('p', slots.length ? (item.grid ? 'Artwork from SteamGridDB' : 'Original Steam artwork · App ' + game.id) : 'No original artwork available. Title artwork will be used.'));
    for (const [slot, file] of slots) {
      const image = element('img');
      image.src = '/editor/art/' + file;
      image.alt = image.title = slot;
      preview.append(image);
    }
    const grid = element('a', 'View on SteamGridDB ↗');
    grid.href = 'https://www.steamgriddb.com/' + (item.grid ? 'game/' + item.grid : 'steam/' + game.id);
    grid.target = '_blank';
    grid.rel = 'noopener';
    preview.append(grid);
    clearArt.hidden = false;
    matches.textContent = slots.length
      ? game.name + ' · Imported ' + slots.map(([slot]) => slot).join(', ') + '.'
        + (item.grid ? ' This game is not on Steam, so only its cover is available.' : '')
      : game.name + ' · No original assets were available. Publish to use generated title artwork.';
    if (inferred) {
      matches.replaceChildren(element('p', 'Matched from filename · ' + game.name),
        addButton('Change match', () => {
          clearArt.click();
          lookup.value = game.name;
          updateGridLink();
          lookup.focus();
          lookup.select();
          searchGames();
        }));
    }
  } catch (error) {
    if (id === lookupRequest) matches.textContent = error.message || 'Lookup failed. Try again.';
  } finally {
    if (id === lookupRequest) publish.disabled = false;
  }
}
async function searchGames(terms) {
  if (!terms) automatic = false;
  const id = ++lookupRequest;
  const direct = !terms && isGameLink();
  publish.disabled = Boolean(terms || direct);
  matches.textContent = terms ? 'Matching game filename…' : direct ? 'Looking up game link…' : 'Searching…';
  try {
    const items = [];
    for (const q of terms || [lookup.value]) {
      const response = await fetch('/editor/search?' + new URLSearchParams({q}));
      const results = await response.json();
      if (!response.ok) throw new Error(results.error);
      if (id !== lookupRequest) return;
      if (direct && results.length === 1) return selectGame(results[0]);
      if (terms) {
        const exact = results.filter(item => titleKey(item.name) === titleKey(q));
        if (exact.length === 1) return selectGame(exact[0], true);
      }
      for (const result of results) {
        if (!items.some(item => item.id === result.id)) items.push(result);
      }
    }
    matches.replaceChildren();
    if (terms && items.length) matches.append(element('p', 'Choose the matching Steam release.'));
    for (const item of items) matches.append(addButton(item.name + ' · ' + item.id, () => selectGame(item)));
    if (!items.length) matches.textContent = 'No Steam releases found. Try another title or enter the details below.';
  } catch (error) {
    if (id === lookupRequest) matches.textContent = error.message || 'Search failed. Try again.';
  } finally {
    if (id === lookupRequest) publish.disabled = false;
  }
}
document.querySelector('#search').onclick = () => searchGames();
// Lantern Engine only runs Bloodborne, which is not on Steam, so fill in its details directly.
runtime.addEventListener('change', () => {
  if (runtime.value === 'lantern' && !fields.selection.value) selectGame({grid: 5246746});
});
lookup.addEventListener('keydown', event => {
  if (event.key === 'Enter') { event.preventDefault(); searchGames(); }
});

const archiveStatus = document.querySelector('#archive-status');
const archivePrograms = document.querySelector('#archive-programs');
const archiveExe = document.querySelector('#archive-exe');
const clearArchiveButton = document.querySelector('#cancel-archive');
const uploadInput = document.querySelector('#upload-archive');
const archiveBrowse = document.querySelector('#browse-archives');

const deleteSource = document.querySelector('#delete-source');
const progress = document.querySelector('#import-progress');
let archiveSize = 0;

function trackImport(ticket) {
  const bar = progress.querySelector('progress');
  const label = progress.querySelector('span');
  const controller = new AbortController();
  let timer;
  label.textContent = 'Preparing import…';
  bar.removeAttribute('value');
  progress.hidden = false;
  async function refresh() {
    try {
      const response = await fetch('/editor/archive/progress/' + ticket, {signal: controller.signal});
      if (response.ok) {
        const {phase, completed} = await response.json();
        if (controller.signal.aborted) return;
        if (archiveSize && phase === 'Extracting') {
          const percent = Math.min(100, Math.floor(completed * 100 / archiveSize));
          bar.value = percent;
          label.textContent = phase + ' · ' + percent + '%';
        } else if (phase === 'Publishing') {
          bar.removeAttribute('value');
          label.textContent = 'Publishing library entry…';
        }
      }
    } catch {
      // The publish response reports the outcome even if a progress update is missed.
    }
    if (!controller.signal.aborted) timer = setTimeout(refresh, 600);
  }
  timer = setTimeout(refresh, 200);
  return () => {
    controller.abort();
    clearTimeout(timer);
    progress.hidden = true;
  };
}

function clearArchive() {
  resetSuggestion();
  deleteSource.hidden = true;
  fields.delete_source.checked = false;
  fields.delete_source.disabled = true;
  archiveSize = 0;
  fields.archive.value = '';
  fields.folder.value = '';
  fields.exe.value = '';
  archivePrograms.hidden = true;
  clearArchiveButton.hidden = true;
  archiveStatus.textContent = '';
  uploadInput.value = '';
}

async function loadArchive(filename, getSource) {
  if (importing) return;
  importing = true;
  clearArchive();
  archiveBrowse.disabled = uploadInput.disabled = document.querySelector('#browse').disabled = true;
  try {
    const source = await getSource();
    archiveStatus.textContent = 'Reading ' + filename + '…';
    const response = await fetch('/editor/archive?' + new URLSearchParams({source}));
    const data = await response.json();
    if (!response.ok) throw new Error(data.error);
    fields.archive.value = source;
    archiveSize = data.size;
    deleteSource.hidden = !source.startsWith('server:');
    fields.delete_source.disabled = !data.can_delete;
    document.querySelector('#delete-hint').hidden = data.can_delete;
    const folder = filename.replace(/\.(rar|zip|tar(?:\.(?:gz|bz2|xz))?|tgz|tbz2|txz)$/i, '');
    fields.folder.value = folder;

    const programs = data.executables;
    archiveExe.replaceChildren(new Option('Choose an executable', ''));
    for (const path of programs) archiveExe.add(new Option(path, path));
    const candidates = programs.filter(path => !/(?:^|\/)(?:_commonredist|redist)(?:\/|$)|(?:crashhandler|unins\d*|setup)\w*\.exe$/i.test(path));
    fields.exe.value = archiveExe.value = candidates.length === 1 ? candidates[0] : '';
    suggestTitle(folder, fields.exe.value);
    archivePrograms.hidden = !programs.length || runtime.value !== 'windows';
    clearArchiveButton.hidden = false;
    archiveStatus.textContent = filename + ' · Ready to extract on publish.';
  } catch (error) {
    archiveStatus.textContent = error.message || 'Could not read the archive.';
  } finally {
    importing = false;
    archiveBrowse.disabled = uploadInput.disabled = document.querySelector('#browse').disabled = false;
  }
}

if (archiveBrowse) {
  archiveBrowse.onclick = () => {
    browsingArchives = true;
    chooseFolder.hidden = true;
    dialog.showModal();
    browse('');
  };
  archiveExe.onchange = () => {
    fields.exe.value = archiveExe.value;
    suggestTitle(fields.folder.value, fields.exe.value);
  };
  clearArchiveButton.onclick = clearArchive;
  uploadInput.onchange = () => {
    const file = uploadInput.files[0];
    if (!file) return;
    loadArchive(file.name, async () => {
      let token = '';
      let offset = 0;
      if (!file.size) throw new Error('The archive is empty.');
      while (offset < file.size) {
        archiveStatus.textContent = 'Uploading ' + file.name + ' · ' + Math.floor(100 * offset / file.size) + '%';
        const body = new FormData();
        body.set('csrf', fields.csrf.value);
        body.set('filename', file.name);
        body.set('token', token);
        body.set('offset', String(offset));
        body.set('chunk', file.slice(offset, offset + 8 * 1024 * 1024));
        const response = await fetch('/editor/archive/upload', {method: 'POST', body});
        const data = await response.json();
        if (!response.ok || data.offset <= offset) throw new Error(data.error || 'Upload interrupted. Select the file to retry.');
        token = data.token;
        offset = data.offset;
      }
      return 'upload:' + token;
    });
  };
  runtime.addEventListener('change', () => {
    archivePrograms.hidden = !fields.archive.value || archiveExe.options.length < 2 || runtime.value !== 'windows';
  });
  form.addEventListener('submit', async event => {
    if (!fields.archive.value && !importing) return;
    event.preventDefault();
    if (importing || publish.disabled) return;
    importing = true;
    const publishError = document.querySelector('#publish-error');
    publishError.hidden = true;
    const ticket = Array.from(crypto.getRandomValues(new Uint8Array(16)),
      byte => byte.toString(16).padStart(2, '0')).join('');
    const stopProgress = trackImport(ticket);
    try {
      publish.disabled = true;
      publish.textContent = 'Extracting and publishing…';
      const body = new FormData(form);
      body.set('progress_ticket', ticket);
      const response = await fetch(form.action, {
        method: 'POST', body, headers: {Accept: 'application/json'}
      });
      const result = await response.json().catch(() => null);
      if (!response.ok) {
        const fallback = response.status === 403
          ? 'Refresh the page to renew your session, then select the archive again.'
          : 'Check the server logs for this request.';
        throw new Error(result?.error || `Server returned HTTP ${response.status}. ${fallback}`);
      }
      if (!result?.id) throw new Error('The server did not confirm publication. Check the library before retrying.');
      location.assign('/');
    } catch (error) {
      publishError.textContent = 'Publish failed. ' + (error.message || 'Check the server connection.');
      publishError.hidden = false;
      publishError.focus();
      publish.disabled = false;
      publish.textContent = 'Publish version';
    } finally {
      stopProgress();
      importing = false;
    }
  });
}
