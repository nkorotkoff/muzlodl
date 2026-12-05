<script>

  import { t, langStore, setLangStore } from '../lib/i18n.js';
  $: _lang = $langStore;
  import { api, BASE } from '../lib/api.js';
  import { onMount } from 'svelte';
  let tab='general'; let saveText=''; let saveTimer=null;
  let s={ admin_username:'', acoustid_api_key:'', acoustid_verify:false, acoustid_min_score:'0.5', quality:'128', parallel:'4', max_path_len:'0', enrich:'true' };
  let sources=[]; let sourcesAuto=true;
  let cloud={ backend:'yandex', login:'', password:'', root:'music' };
  let cloudStatus='...'; let cloudMsg='';
  let doctor=[]; let doctorLoading=false;
  let reencodeBitrate='128'; let reencodeProgress='';
  let syncMode='manual';
  let sub={ username:'', password:'', password_set:false };
  let subMsg='';
  let sp={ configured:false, account:null, autosync:true, interval_hours:6, max_new_per_run:50, sources:[], running:false, last:null, last_error:'' };
  let spUrl=''; let spMsg=''; let spTimer=null; let spCookie=''; let spCookieMsg='';
  const origin = typeof window !== 'undefined' ? window.location.origin + BASE : '';
  let maintMsg='';
  function switchTab(n){ tab=n; try{localStorage.setItem('settings-tab', n);}catch(e){} }
  function scheduleSave(){
    saveText=t('settings.saving'); clearTimeout(saveTimer);
    saveTimer=setTimeout(async()=>{
      try{
        const payload={ ...s, sources: JSON.stringify(sources), sources_auto: sourcesAuto ? 'true':'false', acoustid_verify: s.acoustid_verify ? 'true':'false' };
        if(s.password) payload.password=s.password; else delete payload.password;
        await api('/api/settings', {method:'PUT', body: JSON.stringify(payload)});
        saveText=t('settings.saved'); setTimeout(()=> saveText='', 1200);
      }catch(e){ saveText=''; }
    }, 400);
  }
  async function load(){
    try{
      const d=await api('/api/settings');
      Object.assign(s, { admin_username: d.admin_username||'', acoustid_api_key: d.acoustid_api_key||'', acoustid_verify: d.acoustid_verify==='true', acoustid_min_score: d.acoustid_min_score||'0.5', quality: d.quality||'128', parallel: d.parallel||'4', max_path_len: d.max_path_len||'0', enrich: d.enrich||'true' });
      s.password='';
      sourcesAuto = (d.sources_auto !== 'false');
      try{ sources = JSON.parse(d.sources||'[]'); if(!Array.isArray(sources)) sources=[]; }catch(e){ sources=[]; }
    }catch(e){}
    try{ const c=await api('/api/cloud/status'); cloudStatus = c.configured ? `${c.backend} ${c.reachable?'✅':''} /${c.root||'music'}` : t('settings.cloudNotConfigured'); if(c.configured){ cloud.backend=c.backend; cloud.login=c.login||''; cloud.root=c.root||'music'; cloud.password=''; } if(c.sync_mode) syncMode=c.sync_mode; }catch(e){ cloudStatus=''; }
    try{ const sc=await api('/api/subsonic/config'); sub.username=sc.username||''; sub.password_set=!!sc.password_set; sub.password=''; }catch(e){}
  }
  async function saveSubsonic(){
    subMsg='';
    try{
      await api('/api/subsonic/config', {method:'POST', body: JSON.stringify({username: sub.username, password: sub.password})});
      subMsg='✅ '+t('common.configured'); sub.password=''; load();
    }catch(e){ subMsg='❌ '+(e.message||'error'); }
  }
  async function loadSpotify(){
    try{ sp = await api('/api/spotify/status'); }catch(e){}
  }
  async function checkSpotify(){
    spMsg=t('settings.cloudChecking');
    try{
      const d=await api('/api/spotify/check', {method:'POST'});
      spMsg=`✅ ${d.me.name} (${d.me.product||'?'}) — liked ${d.counts.liked}, playlists ${d.counts.playlists}`;
      loadSpotify();
    }catch(e){ spMsg='❌ '+(e.message||'error'); }
  }
  function pollSpotify(){
    clearInterval(spTimer);
    spTimer=setInterval(async()=>{
      try{
        const d=await api('/api/spotify/status'); sp=d;
        if(!d.running){
          clearInterval(spTimer);
          const l=d.last;
          if(l) spMsg = l.ok ? `✅ ${(l.sources||[]).reduce((n,s)=>n+(s.enqueued||0),0)} new` : '❌ '+(l.error||'error');
          loadSpotify();
        }
      }catch(e){ clearInterval(spTimer); }
    }, 2000);
  }
  async function syncSpotify(){
    spMsg=t('settings.spotifyRunning');
    try{ await api('/api/spotify/sync', {method:'POST', body: JSON.stringify({})}); sp.running=true; pollSpotify(); }
    catch(e){ spMsg='❌ '+(e.message||'error'); }
  }
  async function addSpotify(){
    const v=spUrl.trim(); if(!v) return;
    try{
      await api('/api/spotify/sources', {method:'POST', body: JSON.stringify({url: v})});
      spUrl=''; await loadSpotify();
    }catch(e){ spMsg='❌ '+(e.message||'error'); }
  }
  async function removeSpotify(id){
    try{ await api('/api/spotify/sources/'+id, {method:'DELETE'}); await loadSpotify(); }
    catch(e){ spMsg='❌ '+(e.message||'error'); }
  }
  async function toggleSpotify(src){
    try{ await api('/api/spotify/sources/'+src.id, {method:'PATCH', body: JSON.stringify({enabled: !src.enabled})}); await loadSpotify(); }
    catch(e){ spMsg='❌ '+(e.message||'error'); }
  }
  async function saveSpotifySettings(){
    try{
      await api('/api/settings', {method:'PUT', body: JSON.stringify({
        spotify_interval_hours: String(sp.interval_hours),
        spotify_max_new_per_run: String(sp.max_new_per_run),
      })});
    }catch(e){}
  }
  async function saveSpCookie(){
    const v=spCookie.trim(); if(!v) return;
    spCookieMsg=t('settings.saving');
    try{
      const r=await api('/api/spotify/cookie', {method:'POST', body: JSON.stringify({cookie: v})});
      spCookie='';
      spCookieMsg = r.verified
        ? '✅ '+t('settings.spotifyCookieSaved')+(r.account ? ` — ${r.account.name}` : '')
        : '⚠️ '+t('settings.spotifyCookieUnverified')+(r.error ? ': '+r.error : '');
      loadSpotify();
    }catch(e){ spCookieMsg='❌ '+(e.message||'error'); }
  }
  async function removeSpCookie(){
    try{
      await api('/api/spotify/cookie', {method:'DELETE'});
      spCookieMsg='✅ '+t('settings.spotifyCookieRemoved');
      loadSpotify();
    }catch(e){ spCookieMsg='❌ '+(e.message||'error'); }
  }
  async function toggleAutosync(){
    const next = !sp.autosync;
    sp.autosync = next;
    try{
      await api('/api/settings', {method:'PUT', body: JSON.stringify({
        spotify_autosync: next ? 'on' : 'off',
      })});
    }catch(e){ spMsg='❌ '+(e.message||'error'); }
  }
  async function runDoctor(){
    doctorLoading=true; doctor=[];
    try{
      const d=await api('/api/doctor'); doctor = d.results || d.sources || d || [];
      if(Array.isArray(d)) doctor=d;
    }catch(e){} doctorLoading=false;
  }
  async function saveCloud(){
    cloudMsg=t('settings.cloudChecking');
    try{
      await api('/api/cloud/config', {method:'POST', body: JSON.stringify(cloud)});
      cloudMsg='✅ '+t('common.configured'); load();
    }catch(e){ cloudMsg='❌ '+(e.message||'error'); }
  }
  async function clearCloud(){ await api('/api/cloud/config', {method:'DELETE'}); cloudMsg=t('common.cleared'); load(); }
  async function saveSyncMode(){ try{ await api('/api/cloud/upload', {method:'POST', body: JSON.stringify({mode: syncMode, dry: true})}); }catch(e){} }
  async function uploadCloud(){ maintMsg=t('settings.uploading'); try{ const r=await api('/api/cloud/upload', {method:'POST', body: JSON.stringify({mode: syncMode})}); if(r.message || !r.group_id){ maintMsg='✅ '+t('common.uploaded'); return; } const iv=setInterval(async()=>{ const st=await api('/api/cloud/sync/status'); const p={ok: st.done||0, failed: st.failed||0, total: st.total||0}; maintMsg=`${p.ok} ok, ${p.failed} failed / ${p.total}`; if(!st.running){ clearInterval(iv); maintMsg='✅ '+t('common.uploaded'); } }, 1000); }catch(e){ maintMsg='❌ '+e.message; } }
  async function startReencode(){ maintMsg=t('settings.starting'); try{ const r=await api('/api/library/reencode', {method:'POST', body: JSON.stringify({bitrate: parseInt(reencodeBitrate)})}); const iv=setInterval(async()=>{ const st=await api('/api/download/'+r.job_id); const p=st.progress||{ok:0,total:0}; reencodeProgress = `${p.ok}/${p.total}`; if(st.done){ clearInterval(iv); reencodeProgress='✅ Done'; } }, 1000); }catch(e){ maintMsg='❌ '+e.message; } }
  async function retryFailed(){ maintMsg=t('settings.retrying'); try{ const r=await api('/api/library/retry-failed', {method:'POST'}); maintMsg=t('settings.retryingCount', {n: r.total}); }catch(e){ maintMsg='❌ '+e.message; } }
  onMount(()=>{ const saved=(()=>{try{return localStorage.getItem('settings-tab');}catch(e){return null}})(); if(saved) tab=saved; load(); loadSpotify(); });

</script>


<main>
  <header class="page-header"><h1>{t('settings.title')}</h1><span class="hint" style="min-width:90px;text-align:right">{saveText}</span></header>
  <div class="settings-layout">
    <nav class="settings-tabs" role="tablist">
      <button role="tab" class:tab-active={tab==='general'} on:click={()=>switchTab('general')}>{t('settings.tab.general')}</button>
      <button role="tab" class:tab-active={tab==='sources'} on:click={()=>switchTab('sources')}>{t('settings.tab.sources')}</button>
      <button role="tab" class:tab-active={tab==='audio'} on:click={()=>switchTab('audio')}>{t('settings.tab.audio')}</button>
      <button role="tab" class:tab-active={tab==='cloud'} on:click={()=>switchTab('cloud')}>{t('settings.tab.cloud')}</button>
      <button role="tab" class:tab-active={tab==='subsonic'} on:click={()=>switchTab('subsonic')}>{t('settings.tab.subsonic')}</button>
      <button role="tab" class:tab-active={tab==='spotify'} on:click={()=>{ switchTab('spotify'); loadSpotify(); }}>{t('settings.tab.spotify')}</button>
      <button role="tab" class:tab-active={tab==='system'} on:click={()=>switchTab('system')}>{t('settings.tab.system')}</button>
    </nav>
    <div class="settings-panels">
      {#if tab==='general'}
        <section class="settings-panel"><div class="card"><h3>{t('settings.language')}</h3>
          <select value={localStorage.getItem('lang')||'en'} on:change={(e)=>{ setLangStore(e.target.value); }}><option value="en">English</option><option value="ru">Русский</option></select>
        </div></section>
      {:else if tab==='sources'}
        <section class="settings-panel"><div class="card"><h3>{t('settings.sources')}</h3>
          <label><input type="checkbox" bind:checked={sourcesAuto} on:change={scheduleSave}> {t('settings.sourcesAuto')}</label>
          <p class="hint">{t('settings.sourcesAutoHint')}</p>
          {#if !sourcesAuto}
            <p class="hint">{t('settings.sourcesHint')}</p>
            <div id="sources-list">{#each sources as src, i}<div class="source-row"><span class="source-name">{src}</span>
                {#if i>0}<button on:click={()=>{ const a=[...sources]; [a[i-1],a[i]]=[a[i],a[i-1]]; sources=a; scheduleSave(); }}>↑</button>{/if}
                {#if i < sources.length-1}<button on:click={()=>{ const a=[...sources]; [a[i],a[i+1]]=[a[i+1],a[i]]; sources=a; scheduleSave(); }}>↓</button>{/if}
              </div>{/each}</div>
          {/if}
          <button on:click={runDoctor} style="margin-top:.75rem">{t('settings.testSources')}</button>
          {#if doctorLoading}<p class="hint">{t('settings.testing')}</p>{/if}
          {#if doctor.length}<div style="margin-top:.75rem">{#each doctor as d}<div style="font-size:.85rem">{d.name||d.source}: {d.status||d.available}</div>{/each}</div>{/if}
        </div></section>
      {:else if tab==='audio'}
        <section class="settings-panel">
          <div class="card"><h3>{t('settings.acoustid')}</h3><p class="hint">{t('settings.acoustidHint')}</p>
            <label>{t('settings.apiKey')} <input type="text" bind:value={s.acoustid_api_key} on:input={scheduleSave}></label>
            <label><input type="checkbox" bind:checked={s.acoustid_verify} on:change={scheduleSave}> {t('settings.verify')}</label>
            <label>{t('settings.minScore')} <input type="number" bind:value={s.acoustid_min_score} min="0" max="1" step="0.1" on:input={scheduleSave}></label>
          </div>
          <div class="card" style="margin-top:1rem"><h3>{t('settings.reencode')}</h3>
            <label>{t('settings.targetBitrate')} <select bind:value={reencodeBitrate}><option value="64">64</option><option value="96">96</option><option value="128">128</option></select></label>
            <button on:click={startReencode}>{t('settings.reencodeLibrary')}</button>
            {#if reencodeProgress}<p class="hint">{reencodeProgress}</p>{/if}
          </div>
        </section>
      {:else if tab==='cloud'}
        <section class="settings-panel"><div class="card"><h3>{t('settings.cloud')}</h3><div>{cloudStatus}</div>
          <div style="margin-top:.75rem">
            <select bind:value={cloud.backend}><option value="yandex">Yandex.Disk (WebDAV)</option><option value="yandex_rest">Yandex.Disk (REST)</option><option value="mailru">Cloud.Mail.ru</option><option value="telegram">Telegram (channel)</option></select>
            {#if cloud.backend==='telegram'}
              <label>Channel ID <input type="text" placeholder="-1001234567890" bind:value={cloud.login}></label>
              <label>Bot token <input type="password" placeholder="from @BotFather" bind:value={cloud.password}></label>
              <p class="hint">{t('settings.telegramHint')}</p>
            {:else}
            <label>{t('settings.login')} <input type="text" bind:value={cloud.login}></label>
            <label>{t('settings.appPassword')} <input type="password" bind:value={cloud.password}></label>
            {/if}
            {#if cloud.backend!=='telegram'}
            <label>{t('settings.rootFolder')} <input type="text" bind:value={cloud.root}></label>
            {/if}
            <div class="btn-row"><button on:click={saveCloud}>{t('settings.saveTest')}</button><button class="btn-del" on:click={clearCloud}>{t('settings.remove')}</button></div>
            {#if cloudMsg}<p class="hint">{cloudMsg}</p>{/if}
          </div>
          <div style="margin-top:.75rem">
            <label>{t('settings.syncMode')} <select bind:value={syncMode} on:change={saveSyncMode}><option value="manual">{t('settings.syncManual')}</option><option value="auto">{t('settings.syncAuto')}</option></select></label>
            <p class="hint">{t('settings.syncHint')}</p>
          </div>
          <button on:click={uploadCloud} class="btn-primary" style="margin-top:.75rem">{t('settings.uploadLibrary')}</button>
        </div></section>
      {:else if tab==='subsonic'}
        <section class="settings-panel"><div class="card"><h3>{t('settings.subsonic')}</h3>
          <p class="hint">{t('settings.subsonicHint')}</p>
          <p class="hint">{t('settings.subsonicUrl')}: <code>{origin}/rest</code></p>
          <label>{t('settings.subsonicUser')} <input type="text" bind:value={sub.username}></label>
          <label>{t('settings.subsonicPass')} <input type="password" placeholder={sub.password_set ? t('settings.subsonicPassSet') : ''} bind:value={sub.password}></label>
          <div class="btn-row"><button on:click={saveSubsonic}>{t('settings.saveTest')}</button></div>
          {#if subMsg}<p class="hint">{subMsg}</p>{/if}
        </div></section>
      {:else if tab==='spotify'}
        <section class="settings-panel">
          <div class="card"><h3>{t('settings.spotify')}</h3>
            <p class="hint">{t('settings.spotifyHint')}</p>
            <p class="hint">{sp.configured ? '✅ ' + t('settings.spotifyCookieSet') : '⚠️ ' + t('settings.spotifyCookieMissing')}</p>
            {#if sp.account}<p class="hint">{t('settings.spotifyAccount')}: {sp.account.name} ({sp.account.product||'?'})</p>{/if}
            <p class="hint">{t('settings.spotifyCookieHow')}</p>
            <div style="margin-top:.75rem">
              <label>{t('settings.spotifyCookieInput')} <input type="password" placeholder="AQA…" bind:value={spCookie}></label>
              <div class="btn-row">
                <button on:click={saveSpCookie} disabled={!spCookie.trim()}>{t('settings.spotifyCookieSave')}</button>
                {#if sp.configured}<button class="btn-del" on:click={removeSpCookie}>{t('settings.spotifyCookieRemove')}</button>{/if}
              </div>
              {#if spCookieMsg}<p class="hint">{spCookieMsg}</p>{/if}
            </div>
            <div class="btn-row">
              <button on:click={checkSpotify}>{t('settings.spotifyCheck')}</button>
              <button class="btn-primary" on:click={syncSpotify} disabled={sp.running}>{t('settings.spotifySync')}</button>
            </div>
            {#if sp.running}<p class="hint">{t('settings.spotifyRunning')}</p>{/if}
            {#if spMsg}<p class="hint">{spMsg}</p>{/if}
          </div>
          <div class="card" style="margin-top:1rem"><h3>{t('settings.spotifySources')}</h3>
            {#if !sp.sources.length}<p class="hint">{t('settings.spotifyNoSources')}</p>{/if}
            {#each sp.sources as src}
              <div class="source-row">
                <label><input type="checkbox" checked={!!src.enabled} on:change={()=>toggleSpotify(src)}> {src.name || src.ext_id}</label>
                <span class="hint">{src.counts.total} · {t('settings.spotifyLastSync')}: {src.last_sync || t('settings.spotifyNever')}</span>
                {#if src.last_error}<span class="hint" style="color:#c0392b">{src.last_error}</span>{/if}
                <button class="btn-del" on:click={()=>removeSpotify(src.id)}>{t('settings.spotifyRemove')}</button>
              </div>
            {/each}
            <div style="margin-top:.75rem">
              <input type="text" placeholder={t('settings.spotifyAddPlaceholder')} bind:value={spUrl}>
              <button on:click={addSpotify}>{t('settings.spotifyAdd')}</button>
            </div>
          </div>
          <div class="card" style="margin-top:1rem">
            <label><input type="checkbox" checked={!!sp.autosync} on:change={toggleAutosync}> {t('settings.spotifyAutosync')}</label>
            <p class="hint">{t('settings.spotifyAutosyncHint')}</p>
            <label>{t('settings.spotifyInterval')} <select bind:value={sp.interval_hours} disabled={!sp.autosync} on:change={saveSpotifySettings}>
              <option value={0}>{t('settings.spotifyOff')}</option>
              <option value={1}>1 {t('settings.spotifyHours')}</option>
              <option value={3}>3 {t('settings.spotifyHours')}</option>
              <option value={6}>6 {t('settings.spotifyHours')}</option>
              <option value={12}>12 {t('settings.spotifyHours')}</option>
              <option value={24}>24 {t('settings.spotifyHours')}</option>
            </select></label>
            <label>{t('settings.spotifyMaxNew')} <input type="number" min="1" max="1000" bind:value={sp.max_new_per_run} on:change={saveSpotifySettings}></label>
          </div>
        </section>
      {:else}
        <section class="settings-panel">
          <div class="card"><h3>{t('settings.maintenance')}</h3><div class="btn-row"><button on:click={retryFailed}>{t('settings.retryFailed')}</button></div>{#if maintMsg}<p class="hint">{maintMsg}</p>{/if}</div>
          <div class="card" style="margin-top:1rem"><h3>{t('settings.security')}</h3>
            <label>{t('settings.adminUsername')} <input type="text" bind:value={s.admin_username} on:input={scheduleSave}></label>
            <label>{t('settings.newPassword')} <input type="password" placeholder={t('settings.newPasswordPlaceholder')} on:change={(e)=>{ s.password=e.target.value; scheduleSave(); }}></label>
            <p class="hint">{t('settings.passwordHint')}</p>
          </div>
        </section>
      {/if}
    </div>
  </div>
</main>

