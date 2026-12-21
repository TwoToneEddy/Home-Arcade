import { callable, definePlugin, FileSelectionType, getExternalResourceURL, openFilePicker } from "@decky/api";
import { ButtonItem, Navigation, PanelSection, PanelSectionRow, TextField } from "@decky/ui";
import { Fragment, useEffect, useRef, useState } from "react";

type SyncStatus = {level: "green" | "amber" | "red" | "off"; text: string};
type SaveFolder = {gid: string; path: string; count: number; size: number; error?: string};
type Game = {customSaves?: boolean; sync?: SyncStatus; revision: string; hasCover?: boolean; path: string; id: string; name: string; version: string; installed: boolean; update?: boolean; pending?: boolean; appid?: number};
type Removal = {id: string; name: string; appid?: number};
type PendingPair = {id: string; server: string};
type PluginUpdate = {version: string; sha256: string};
type Library = {version?: string; pluginUpdate?: PluginUpdate | null; sync: SyncStatus; pendingPair?: PendingPair; paired: boolean; server: string; online: boolean; message: string; games: Game[]; removals: Removal[]};
type Shortcut = {windows: boolean; name: string; exe: string; directory: string; options: string; appid?: number};
type Job = {id: string; gid: string; account: string; action: string; state: string; percent?: number; message: string};
const request = callable<[Record<string, unknown>], unknown>("request");
const start = callable<[string,string,string], Job>("start");
const status = callable<[], Job | null>("status");
const acknowledge = callable<[string], void>("acknowledge");

function account() {
  const steamID = window.App?.m_CurrentUser?.strSteamID;
  if (!steamID) throw new Error("Sign in to Steam to use Home Arcade.");
  return String(BigInt(steamID) & 0xffffffffn);
}
function rpc<T>(action: string, fields: Record<string, unknown> = {}) {
  return request({ action, ...fields, account: account() }) as Promise<T>;
}

function shortcutDetails(appid: number) {
  return new Promise<{options:string; compat:string}>((resolve,reject) => {
    let registration: {unregister(): void} | undefined;
    const timer = window.setTimeout(() => {
      registration?.unregister();
      reject(new Error("Steam shortcut details timed out. Try again."));
    }, 5000);
    registration = SteamClient.Apps.RegisterForAppDetails(appid, details => {
      window.clearTimeout(timer);
      queueMicrotask(() => registration?.unregister());
      resolve({options:details.strShortcutLaunchOptions || details.strLaunchOptions || "", compat:details.strCompatToolName});
    });
  });
}

// Steam owns its shortcut database while it is running. Only change an existing
// shortcut after Steam confirms that its launch options identify this game.
async function owned(appid: number, gid: string) {
  if (!window.appStore || window.appStore.m_bIsInitialized === false) throw new Error("Steam is loading the library. Try again shortly.");
  const app = window.appStore.GetAppOverviewByAppID(appid);
  if (!app) return false;
  if (app.app_type !== 1073741824) throw new Error("Steam ID belongs to another application.");
  const {options} = await shortcutDetails(appid);
  if (!options.endsWith(` steam-play ${gid} %command%`) && ![ `play ${gid}`, `-m homearcade.client play ${gid}` ].includes(options))
    throw new Error("Steam shortcut ownership could not be confirmed.");
  return true;
}

async function register(gid: string) {
  const s = await rpc<Shortcut>("shortcut",{gid});
  let appid = s.appid;
  const exe = `"${s.exe}"`;
  const cwd = `"${s.directory}"`;
  if (!appid || !(await owned(appid,gid))) {
    const assigned = await SteamClient.Apps.AddShortcut(s.name,exe,cwd,s.options);
    if (!Number.isInteger(assigned) || assigned === 0) throw new Error("Steam could not create the shortcut.");
    appid = assigned >>> 0;
    // The setters are ignored until the new overview reaches Steam's app store.
    for (let attempt = 0; !window.appStore.GetAppOverviewByAppID(appid); attempt++) {
      if (attempt >= 50) {
        SteamClient.Apps.RemoveShortcut(appid);
        throw new Error("Steam did not finish adding the shortcut. Retry Steam setup.");
      }
      await new Promise(resolve => window.setTimeout(resolve, 100));
    }
  }
  SteamClient.Apps.SetShortcutLaunchOptions(appid,s.options);
  SteamClient.Apps.SetShortcutExe(appid,exe);
  SteamClient.Apps.SetShortcutStartDir(appid,cwd);
  const art = await rpc<{icon:string; position:string}>("attach",{gid,appid});
  if (s.windows && !(await shortcutDetails(appid)).compat) {
    const tools = await SteamClient.Apps.GetAvailableCompatTools(appid);
    const proton = tools.find(tool=>tool.strToolName === "proton_experimental")
      || tools.find(tool=>tool.strToolName.startsWith("proton_"));
    if (proton) SteamClient.Apps.SpecifyCompatTool(appid,proton.strToolName);
  }
  const slots = ["cover","banner","logo","header"];
  const images = [];
  for (const slot of slots) images.push(await rpc<string>("grid_image",{gid,slot}));
  await Promise.all(slots.map((_,type)=>SteamClient.Apps.ClearCustomArtworkForApp(appid!,type)));
  await new Promise(resolve => window.setTimeout(resolve,500));
  for (const [type,image] of images.entries())
    await SteamClient.Apps.SetCustomArtworkForApp(appid,image,"png",type);
  await SteamClient.Apps.SetCustomLogoPositionForApp(appid,art.position);
  SteamClient.Apps.SetShortcutIcon(appid,art.icon);
  SteamClient.Apps.SetShortcutName(appid,s.name);
  await rpc("ready",{gid,appid});
}

async function remove(item: Removal) {
  if (item.appid && await owned(item.appid,item.id))
    SteamClient.Apps.RemoveShortcut(item.appid);
  await rpc("removed",{gid:item.id});
}

// Only one panel lifecycle can finish a given job, including a quick close/reopen.
let finishing: Promise<void> | undefined;
function finish(job: Job) {
  if (finishing) return finishing;
  finishing = (async () => {
    try {
      if (job.account !== account()) throw new Error("Switch back to the Steam account that started this operation.");
      if (job.state === "error") throw new Error(job.message);
      if (job.action === "uninstall") {
        const lib = await rpc<Library>("catalog");
        const item = lib.removals.find(r => r.id === job.gid);
        if (item) await remove(item);
      } else {
        await register(job.gid);
      }
    } finally {
      await acknowledge(job.id);
    }
  })().finally(() => { finishing = undefined; });
  return finishing;
}

// The Quick Access panel unmounts when the sidebar closes, as it can for the folder picker.
// So the chosen folder is kept here, and poll() shows it in whichever panel is open.
let chosenFolder: SaveFolder | null = null;
const lastGame = new Map<string, string>();
function libraryKey(server: string) {
  return JSON.stringify([account(), server]);
}

function GameRow({game, server, online, selected}: {game: Game; server: string; online: boolean; selected: boolean}) {
  const source = online && game.hasCover
    ? server.replace(/\/$/, "") + "/artwork/" + encodeURIComponent(game.id) + "?size=thumb&v=" + encodeURIComponent(game.revision)
    : "";
  const [failed, setFailed] = useState("");
  const initials = game.name.trim().split(/\s+/).slice(0, 2).map(word => Array.from(word)[0]).join("");
  const hue = Array.from(game.name).reduce((sum, c) => sum + c.charCodeAt(0), 0) % 360;
  return <span className="ha-library-row" data-selected={selected}>
    <span aria-hidden="true" className="ha-library-cover" style={{background: `linear-gradient(145deg,hsl(${hue},38%,34%),hsl(${hue},32%,16%))`}}>
      {initials}
      {source && failed !== source && <img src={getExternalResourceURL(source)} alt="" loading="lazy" onError={() => setFailed(source)} />}
    </span>
    <span className="ha-library-copy">
      <strong>{game.name}</strong>
      <small>{game.update ? "Update available" : game.installed ? "Installed" : "Available"} · v{game.version}</small>
    </span>
  </span>;
}

// Same colours as the desktop app.
const lights = {green: "#4fd17f", amber: "#ffad33", red: "#ff5c57", off: "#5d6d6a"};

function SyncLight({status}: {status: SyncStatus}) {
  return <div className="ha-sync"><span aria-hidden="true" style={{background:lights[status.level]}}/><div>{status.text}</div></div>;
}

function Panel() {
  const [lib,setLib] = useState<Library>();
  const [gid,select] = useState("");
  const [server,setServer] = useState("");
  const [hosts,setHosts] = useState<string[]>([]);
  const [manual,setManual] = useState(false);
  const [pending,setPending] = useState<PendingPair|null>(null);
  const [scanning,setScanning] = useState(false);
  const [pairing,setPairing] = useState(false);
  const [confirm,setConfirm] = useState(false);
  const [saveFolder,setSaveFolder] = useState<SaveFolder|null>(chosenFolder);
  const keepFolder = (folder: SaveFolder | null) => { chosenFolder = folder; setSaveFolder(folder); };
  const [busy,setBusy] = useState(false);
  const [job,setJob] = useState<Job|null>(null);
  const [message,setMessage] = useState("");
  const locked = useRef(false);

  async function refresh() {
    const data = await rpc<Library>("catalog");
    setLib(data);
    setPending(data.pendingPair || null);
    setServer(previous=>previous || data.server);
    const remembered = lastGame.get(libraryKey(data.server));
    select(previous => [previous, remembered].find(id => data.games.some(g => g.id === id)) || data.games[0]?.id || "");
    setConfirm(false);
  }
  async function act(fn: () => Promise<unknown>) {
    if (locked.current) return;
    locked.current=true; setBusy(true); setMessage("");
    try { await fn(); } catch(e) { setMessage(String(e)); }
    finally { locked.current=false; setBusy(false); }
  }
  useEffect(() => {
    let active=true;
    let timer: number;
    async function poll(initial=false) {
      try {
        const current=await status();
        if (!active) return;
        setJob(current);
        setSaveFolder(chosenFolder);
        if (initial && current) select(current.gid);
        if (current && current.state !== "working") {
          try { await finish(current); if(active) setMessage(current.action === "uninstall" ? "Game removed from Steam." : "Ready in your Steam library."); }
          catch(e) { if(active) setMessage(String(e)); }
          if(active) { setJob(null); await refresh(); }
        } else if (initial) await refresh();
      } catch(e) { if(active) setMessage(String(e)); }
      finally { if(active) timer=window.setTimeout(poll,1500); }
    }
    void poll(true);
    return () => {active=false; window.clearTimeout(timer);};
  },[]);
  const choosing = !!lib && (!lib.paired || pairing || !!pending);
  useEffect(() => {
    if (!choosing || pending) return;
    let active = true;
    let timer: number;
    async function scan() {
      setScanning(true);
      try {
        const found = await rpc<string[]>("discover_hosts");
        if (active) setHosts(found);
      } catch (error) {
        if (active) setMessage(String(error));
      } finally {
        if (active) {
          setScanning(false);
          timer = window.setTimeout(scan, 10000);
        }
      }
    }
    void scan();
    return () => { active=false; window.clearTimeout(timer); };
  },[choosing,pending?.id]);
  useEffect(() => {
    if (!pending) return;
    const id = pending.id;
    let active = true;
    let timer: number;
    async function check() {
      try {
        const state = await rpc<string>("pair_status",{id});
        if (!active) return;
        if (state !== "pending") {
          setPending(null);
          setPairing(false);
          setMessage(state === "approved" ? "Deck paired." : state === "denied" ? "Pairing declined." : "Pairing expired. Select your server to try again.");
          await refresh();
          return;
        }
        setMessage("");
      } catch(error) { if (active) setMessage(String(error)); }
      if (active) timer = window.setTimeout(check,2500);
    }
    void check();
    return () => {active=false; window.clearTimeout(timer);};
  },[pending?.id]);
  const pairHost = async (url: string) => {
    setPending(await rpc<PendingPair>("pair_request",{server:url}));
  };
  const disabled=busy || !!job;
  const btn=(title: string, fn: ()=>Promise<unknown>, unavailable=false) =>
    <PanelSectionRow><ButtonItem layout="below" disabled={disabled || unavailable} onClick={()=>void act(fn)}>{title}</ButtonItem></PanelSectionRow>;
  const begin=async (op:string) => {setConfirm(false);setJob(await start(op,gid,account()));};
  return <>
    <style>{`
      .ha-library-row {display:flex;align-items:center;gap:12px;text-align:left;width:100%;box-sizing:border-box;padding:2px 0}
      .ha-library-cover {position:relative;display:grid;place-items:center;flex:0 0 46px;height:64px;overflow:hidden;border-radius:4px;color:#f5efe0;font-size:17px;font-weight:700;box-shadow:0 2px 5px #0005}
      .ha-library-row[data-selected="true"] .ha-library-cover {outline:2px solid #efbb78;outline-offset:2px}
      .ha-library-cover img {position:absolute;inset:0;width:100%;height:100%;object-fit:cover}
      .ha-library-copy {display:flex;flex:1;min-width:0;flex-direction:column;gap:4px;white-space:normal;overflow-wrap:anywhere}
      .ha-library-copy strong {font-size:15px;line-height:1.2}
      .ha-library-copy small,.ha-library-path small {font-size:12px;line-height:1.3;opacity:.8}
      .ha-library-path {margin:4px 0;border-left:2px solid #efbb78;padding:2px 10px;font-size:13px;overflow-wrap:anywhere}
      .ha-sync {display:flex;align-items:center;gap:10px;font-size:13px;overflow-wrap:anywhere}
      .ha-sync span {flex:0 0 12px;height:12px;border-radius:50%}
      .ha-sync div {min-width:0}
    `}</style>
    <PanelSection title="Home Arcade">
      {job && <PanelSectionRow>{job.action} · {job.message}</PanelSectionRow>}
      {job?.state === "working" && job.percent !== undefined && job.percent >= 0 &&
        <PanelSectionRow><div style={{width:"100%"}}>
          Downloading · {job.percent}%
          <progress aria-label="Game download progress" max={100} value={job.percent} style={{width:"100%"}} />
        </div></PanelSectionRow>}
      {lib?.paired && !choosing && <PanelSectionRow><SyncLight status={lib.sync}/></PanelSectionRow>}
      {message && <PanelSectionRow>{message}</PanelSectionRow>}
      {lib?.message && <PanelSectionRow>Offline · {lib.message}</PanelSectionRow>}
      {pending ? <>
        <PanelSectionRow>Match code {pending.id.slice(0,6).toUpperCase()} on the Home Arcade library page at {pending.server}, then choose Approve device.</PanelSectionRow>
        {btn("Cancel request",async()=>{await rpc("pair_cancel");setPending(null);setPairing(false);await refresh();})}
      </> : choosing ? <>
        <PanelSectionRow>{hosts.length ? "Choose your Home Arcade server" : scanning ? "Looking for servers on your LAN…" : "No server found. Searching again shortly."}</PanelSectionRow>
        {hosts.map(url=><div key={url}>{btn("Pair with " + url.replace(/^https?:\/\//, ""),()=>pairHost(url))}</div>)}
        {manual ? <>
          <PanelSectionRow><TextField label="Server URL" value={server} placeholder="http://192.168.1.20:48960" onChange={e=>setServer(e.target.value)} /></PanelSectionRow>
          {btn("Request pairing",()=>pairHost(server),!server)}
        </> : btn("Enter address manually",async()=>setManual(true))}
        {lib?.paired && btn("Save plugin ZIP",async()=>{
          setMessage("Downloading the plugin from your paired server…");
          const path = await rpc<string>("download_plugin");
          setPairing(false);
          setMessage(`Saved to ${path}. Open Decky settings → Developer → Install Plugin from ZIP File.`);
        })}
        {lib?.paired && btn("Cancel",async()=>setPairing(false))}
      </> : lib?.paired ? <>
        {lib.pluginUpdate && btn(`Update plugin to v${lib.pluginUpdate.version}`,async()=>{
          const update = lib.pluginUpdate!;
          // Decky's own installer asks to confirm, then replaces and reloads this plugin.
          const loader = (window as any).DeckyBackend;
          if (!loader?.callable) throw new Error("This Decky Loader can't install updates. Use Server settings → Save plugin ZIP.");
          setMessage("Confirm the update in Decky's prompt.");
          await loader.callable("utilities/install_plugin")(lib.server.replace(/\/+$/, "") + "/clients/decky/download", "Home Arcade", update.version, update.sha256, 2);
        })}
        {btn("Refresh library",refresh)}
        {btn("Server settings",async()=>setPairing(true))}
      </> : null}
      {lib?.version && <PanelSectionRow><small>Home Arcade v{lib.version}{lib.pluginUpdate ? ` · v${lib.pluginUpdate.version} available` : ""}</small></PanelSectionRow>}
    </PanelSection>
    {lib?.paired && !choosing && <PanelSection title="Game library">
      {!lib.games.length && <PanelSectionRow>No games available. Publish a game on your server.</PanelSectionRow>}
      {lib.games.map(game => <Fragment key={game.id}>
        <PanelSectionRow><ButtonItem layout="below" disabled={disabled} onClick={() => {
          lastGame.set(libraryKey(lib.server), game.id);
          select(game.id);
          setConfirm(false);
          keepFolder(null);
        }}><GameRow game={game} server={lib.server} online={lib.online} selected={game.id === gid}/></ButtonItem></PanelSectionRow>
        {game.id === gid && <>
          <PanelSectionRow><div className="ha-library-path"><small>{game.installed ? "Installed in" : "Install location"}</small><br/>{game.path}</div></PanelSectionRow>
          {game.sync && <PanelSectionRow><SyncLight status={{...game.sync,text:"Saves: " + game.sync.text}}/></PanelSectionRow>}
          {game.installed && btn("Sync saves now",async()=>{
            try { await rpc("sync",{gid}); } finally { await refresh(); }
          },!lib.online)}
          {game.installed && !saveFolder && btn("Choose save folder",async()=>{
            lastGame.set(libraryKey(lib.server),gid);
            const from = await rpc<string>("save_start",{gid});
            let path: string;
            // The picker rejects when it is closed without a choice.
            try { path = (await openFilePicker(FileSelectionType.FOLDER,from,false,true,undefined,undefined,true)).path; }
            catch { return; }
            try { keepFolder({gid,path,...await rpc<{count:number;size:number}>("save_folder",{gid,path})}); }
            catch(error) { keepFolder({gid,path,count:0,size:0,error:String(error)}); }
          },!lib.online)}
          {saveFolder?.gid === gid && <>
            <PanelSectionRow><div className="ha-library-path">{saveFolder.error || <>Sync {saveFolder.path} on every device? It holds {saveFolder.count} {saveFolder.count === 1 ? "file" : "files"}, {(saveFolder.size / 1e6).toFixed(1)} MB. Choose the folder that holds only this game's saves.</>}</div></PanelSectionRow>
            {!saveFolder.error && btn("Use this save folder",async()=>{
              try { await rpc("set_save_folder",{gid,path:saveFolder.path}); keepFolder(null); } finally { await refresh(); }
            },!lib.online)}
            {btn("Cancel",async()=>keepFolder(null))}
          </>}
          {game.installed && game.customSaves && btn("Detect save folders automatically",async()=>{
            try { await rpc("set_save_folder",{gid,path:null}); } finally { await refresh(); }
          },!lib.online)}
          {!game.installed && btn("Install game",()=>begin("install"),!lib.online)}
          {game.update && btn("Install update",()=>begin("update"),!lib.online)}
          {game.installed && (game.pending || !game.appid ?
            btn("Repair Steam shortcut and artwork",async()=>{await register(gid);await refresh();}) :
            btn("Open in Steam",async()=>{
              if (!await owned(game.appid!,gid)) {await register(gid);await refresh();return;}
              Navigation.Navigate(`/library/app/${game.appid}`); Navigation.CloseSideMenus();
            }))}
          {game.installed && !game.pending && !!game.appid && btn("Refresh Steam artwork and shortcut",async()=>{await register(gid);await refresh();})}
          {game.installed && !confirm && btn("Uninstall game",async()=>setConfirm(true),!lib.online)}
          {confirm && <>
            <PanelSectionRow>Remove {game.name} from this device? Configured saves sync first. New or changed game files are kept beside the installation.</PanelSectionRow>
            {btn("Confirm uninstall",()=>begin("uninstall"),!lib.online)}
            {btn("Cancel",async()=>setConfirm(false))}
          </>}
        </>}
      </Fragment>)}
      {lib.removals.map(item=><div key={item.id}>{btn(`Finish removing ${item.name}`,async()=>{await remove(item);await refresh();})}</div>)}
    </PanelSection>}
  </>;
}

// An uninstall can finish after the panel has closed. Remove its Steam shortcut then too,
// so the game leaves the library without reopening Home Arcade.
async function watchUninstalls() {
  try {
    const job = await status();
    if (job && job.action === "uninstall" && job.state !== "working" && job.state !== "error"
        && job.account === account()) await finish(job);
  } catch { /* the panel reports problems when it opens */ }
}

export default definePlugin(() => {
  const timer = window.setInterval(() => void watchUninstalls(), 3000);
  return {
  name:"Home Arcade", titleView:<span>Home Arcade</span>, content:<Panel/>,
  onDismount() { window.clearInterval(timer); },
  icon:<svg width="1em" height="1em" style={{display:"block",flexShrink:0}} aria-hidden="true" focusable="false" viewBox="0 0 24 24" fill="currentColor"><path d="M2 19 10 4h4l8 15h-4l-6-11-6 11zm7 0 3-6 3 6z"/></svg>
};
});
