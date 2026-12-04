import {readFile} from 'node:fs/promises';
import {test} from 'node:test';
import assert from 'node:assert/strict';

const source = await readFile(new URL('../../../plugins.v3/qqmusicplaylistsync/dist/assets/view.js', import.meta.url), 'utf8');
const {filterSongs, paginate, downloadStatus, cleanupText, applySongStates, createPlaylistCover} = await import(`data:text/javascript;base64,${Buffer.from(source).toString('base64')}`);
const songs = Array.from({length:321}, (_, i) => ({id:String(i),title:`歌曲${i}`,artists:['歌手'],album:'专辑',
  playlist_ids:i%2 ? ['one'] : ['one','two'],status:i<20 ? 'library' : 'searching'}));

test('search matches song artist and album while combining playlist and status filters', () => {
  assert.equal(filterSongs(songs,'歌曲３２０ 歌手 专辑','two','searching')[0].id, '320');
  assert.equal(filterSongs(songs,'','two','library').length,10);
  assert.equal(filterSongs(songs,'不存在').length,0);
  assert.equal(filterSongs([...songs,{...songs[0],status:'failed'}],'','','unresolved').length,302);
});

test('pagination retains all 321 unique songs including final page and clamps stale pages', () => {
  const ids=[];
  for (let p=1;p<=33;p++) ids.push(...paginate(songs,p).rows.map(song=>song.id));
  assert.equal(new Set(ids).size,321);
  assert.deepEqual(ids,songs.map(song=>song.id));
  assert.equal(paginate(songs,100).page,33);
  assert.equal(paginate([],9).start,0);
});

test('download completion comes from actual progress rather than the plugin submission phase', () => {
  assert.equal(downloadStatus({phase:'started',progress:null}).text,'已核对选曲');
  assert.equal(downloadStatus({state:'stalledDL',progress:.82}).text,'下载中');
  assert.equal(downloadStatus({state:'stoppedDL',progress:.82}).text,'已暂停');
  assert.equal(downloadStatus({state:'stalledUP',progress:1}).text,'下载完成');
  assert.equal(downloadStatus({state:'missing',progress:null}).text,'下载器中未找到');
  assert.equal(downloadStatus({state:'checkingUP',progress:1}).text,'校验中');
});

test('the Vue settings form preserves unknown fields and blank MP defaults when saving', async () => {
  const {createConfig} = await import(`data:text/javascript;base64,${Buffer.from(source).toString('base64')}`);
  const Vue = {defineComponent:value=>value, reactive:value=>value, ref:value=>({value}), onMounted:()=>{},
    h:(type,props,children)=>({type,props,children})};
  const emitted=[];
  const render=createConfig(Vue).setup({initialConfig:{enabled:true,dry_run:false,playlist_urls:'one\ntwo',
    netease_playlist_urls:'https://music.163.com/#/my/m/music/playlist?id=80068278',
    downloader:'',save_path:'',library_path:'',future_option:'keep'}}, {emit:(...args)=>emitted.push(args)});
  const tree=render();
  const visit=node=>{
    if (!node || typeof node!=='object') return;
    if (node.type==='button' && node.props?.['aria-label']==='保存设置') node.props.onClick();
    for (const child of [node.props,node.children].flat()) if (child && typeof child==='object') visit(child);
  };
  visit(tree);
  const saved=emitted.find(item=>item[0]==='save')[1];
  assert.equal(saved.future_option,'keep');
  assert.equal(saved.playlist_urls,'one\ntwo');
  assert.equal(saved.netease_playlist_urls,'https://music.163.com/#/my/m/music/playlist?id=80068278');
  assert.equal(saved.enabled,true);
  assert.equal(saved.dry_run,false);
  assert.equal(saved.unselected_cleanup_days,0);
  for (const key of ['downloader','save_path','library_path']) assert.equal(saved[key],'');
});

test('full album download and cleanup statuses distinguish task removal from an error', () => {
  assert.equal(downloadStatus({download_mode:'full_album',progress:1,state:'queuedUP'}).text,'整专下载完成');
  assert.equal(downloadStatus({cleanup:{state:'done'},state:'missing'}).text,'未入库歌曲已清理');
  assert.match(cleanupText({},0),/自动清理已关闭/);
  assert.match(cleanupText({cleanup:{state:'waiting_library'}},7),/全部入库/);
  assert.match(cleanupText({cleanup:{due_at:1900000000}},7),/累计做种 7 天/);
  assert.match(cleanupText({cleanup:{state:'done',deleted:3}},7),/清理 3 首/);
});

test('retention settings save only whole days within bounds and keep the 60 minute interval', async () => {
  const {createConfig}=await import(`data:text/javascript;base64,${Buffer.from(source).toString('base64')}`);
  const Vue={defineComponent:v=>v,reactive:v=>v,ref:value=>({value}),onMounted:()=>{},
    h:(type,props,children)=>({type,props,children})};
  for (const value of ['7','0','-1','1.5','oops','3651']) {
    const events=[];
    const tree=createConfig(Vue).setup({initialConfig:{unselected_cleanup_days:value}}, {emit:(...args)=>events.push(args)})();
    const visit=node=>{
      if (!node || typeof node!=='object') return;
      if (node.type==='button' && node.props?.['aria-label']==='保存设置') node.props.onClick();
      for (const child of [node.props,node.children].flat()) if (child && typeof child==='object') visit(child);
    };
    visit(tree);
    const saved=events.find(event=>event[0]==='save')?.[1];
    if (['7','0'].includes(value)) {
      assert.equal(saved.unselected_cleanup_days,Number(value));
      assert.equal(saved.interval,60);
    } else assert.equal(saved,undefined);
  }
});

test('live song updates replace subscription labels with actual lifecycle while preserving search metadata', () => {
  const data={songs:songs.slice(0,3).map(song=>({...song,status:'searching'})),downloads:[],status_counts:{searching:3}};
  const before=structuredClone(data);
  const next=applySongStates(data,{song_states:{
    '0':{status:'downloading',status_label:'下载中',progress:.35},
    '1':{status:'library',status_label:'已入库',progress:null},
    '2':{status:'downloaded',status_label:'待入库',progress:1},
    'unknown-id':{status:'library'}},status_updated_at:100});
  assert.equal(next.songs[0].progress,.35);
  assert.equal(next.songs[1].status,'library');
  assert.equal(next.songs[2].status,'downloaded');
  assert.equal(filterSongs(next.songs,'','two','downloading').length,1);
  assert.equal(filterSongs(next.songs,'','','unresolved').length,2);
  assert.deepEqual(next.status_counts,{downloading:1,library:1,downloaded:1});
  assert.deepEqual(data,before);
  const later=applySongStates(next,{song_states:{'0':{status:'library',progress:null}},status_updated_at:115});
  assert.equal(later.status_counts.library,2);
  assert.equal(later.songs[1].title,data.songs[1].title);
  assert.equal(later.status_updated_at,115);
});

test('downloader errors and recovery propagate into the visible song and settings data', () => {
  const data={songs:[songs[0]],downloader_status:{available:true,type:'transmission'}};
  const failed=applySongStates(data,{song_states:{'0':{status:'download_failed',status_message:'无法连接下载器 TR'}},
    downloader_status:{available:false,type:'transmission',error:'无法连接下载器 TR'}});
  assert.equal(failed.downloader_status.available,false);
  assert.equal(failed.songs[0].status_message,'无法连接下载器 TR');
  assert.equal(filterSongs(failed.songs,'','','download_failed').length,1);
  const recovered=applySongStates(failed,{song_states:{'0':{status:'downloading',status_message:'音轨下载中'}},
    downloader_status:{available:true,type:'transmission',error:''}});
  assert.equal(recovered.downloader_status.error,'');
  assert.equal(recovered.songs[0].status,'downloading');
});

test('playlist covers use MP caching, fall back after load failure, and retry when the platform changes the cover', () => {
  const Vue = {defineComponent:value=>value, ref:value=>({value}), h:(type,props,children)=>({type,props,children})};
  const playlist = {title:'我的歌单', cover_url:'https://p1.music.126.net/cover.jpg?a=1&b=2'};
  const render = createPlaylistCover(Vue).setup({playlist,index:0});
  const image = () => render().children.find(child=>child?.type==='img');
  const img = image();
  const sourceUrl = new URL(img.props.src,'https://moviepilot.test');
  assert.equal(sourceUrl.pathname,'/api/v1/system/img/0');
  assert.equal(sourceUrl.searchParams.get('imgurl'),playlist.cover_url);
  assert.equal(sourceUrl.searchParams.get('cache'),'true');
  assert.equal(img.props.alt,'我的歌单的封面');
  img.props.onError();
  assert.equal(image(),undefined);
  assert.equal(render().children[0].type,'svg');
  playlist.cover_url = 'https://p1.music.126.net/new.jpg';
  assert.ok(image());
  playlist.cover_url = '';
  assert.equal(image(),undefined);
});

test('v1.12.0 config parses guardrail and Feiniu Music settings cleanly', async () => {
  const {createConfig, parseSubscribeSites} = await import(`data:text/javascript;base64,${Buffer.from(source).toString('base64')}`);
  assert.deepEqual(parseSubscribeSites('2, 6, 13, 6'), [2, 6, 13]);
  assert.deepEqual(parseSubscribeSites([4, '11', 0, -1]), [4, 11]);
  const Vue = {defineComponent:value=>value, reactive:value=>value, ref:value=>({value}), onMounted:()=>{},
    h:(type,props,children)=>({type,props,children})};
  const emitted = [];
  const tree = createConfig(Vue).setup({initialConfig:{
    max_active_subscriptions: 0,
    batch_limit: 5,
    subscribe_sites: '2, 6, 13',
    give_up_days: 3,
    not_found_cooldown_days: 0,
    fnmusic_enabled: true,
    fnmusic_host: ' http://127.0.0.1:5666 ',
    fnmusic_username: ' alice ',
    fnmusic_password: 'secret-pw',
    fnmusic_playlist_name: '',
    fnmusic_auto_scan: true,
    fnmusic_remove_missing: false,
  }}, {emit:(...args)=>emitted.push(args)})();
  const switches = [];
  const texts = [];
  const visit = node => {
    if (typeof node === 'string' || typeof node === 'number') { texts.push(String(node)); return; }
    if (!node || typeof node !== 'object') return;
    if (node.type === 'input' && node.props?.role === 'switch') switches.push(node.props['aria-label']);
    if (node.type === 'button' && node.props?.['aria-label'] === '保存设置') node.props.onClick();
    for (const child of [node.props, node.children].flat()) visit(child);
  };
  visit(tree);
  assert.ok(!switches.some(label => String(label).includes('移出飞牛')));
  const configText = texts.join(' | ');
  assert.match(configText, /只增不删/);
  assert.match(configText, /版权下架/);
  const saved = emitted.find(item => item[0] === 'save')[1];
  assert.equal(saved.max_active_subscriptions, 0);
  assert.equal(saved.batch_limit, 5);
  assert.deepEqual(saved.subscribe_sites, [2, 6, 13]);
  assert.equal(saved.give_up_days, 3);
  assert.equal(saved.not_found_cooldown_days, 0);
  assert.equal(saved.fnmusic_enabled, true);
  assert.equal(saved.fnmusic_host, 'http://127.0.0.1:5666');
  assert.equal(saved.fnmusic_username, 'alice');
  assert.equal(saved.fnmusic_password, 'secret-pw');
  assert.equal(saved.fnmusic_playlist_name, 'FN');
  assert.equal(saved.fnmusic_remove_missing, false);

  const invalidEvents = [];
  const invalidTree = createConfig(Vue).setup({initialConfig:{give_up_days:-1}}, {emit:(...args)=>invalidEvents.push(args)})();
  visit(invalidTree);
  assert.equal(invalidEvents.find(item => item[0] === 'save'), undefined);
});

test('v1.12.0 page renders not_found, Feiniu Music sync counters, action buttons, and v1.12.0 footer', async () => {
  const {createPage} = await import(`data:text/javascript;base64,${Buffer.from(source).toString('base64')}`);
  let mountedCb;
  const Vue = {
    defineComponent:v=>v,
    ref:v=>({value:v}),
    computed:fn=>({get value(){return fn();}}),
    watch:()=>{},
    onMounted:cb=>{mountedCb=cb;},
    onBeforeUnmount:()=>{},
    h:(type,props,children)=>({type,props,children}),
  };
  const pageData = {
    success: true,
    enabled: true,
    dry_run: false,
    interval_minutes: 60,
    unselected_cleanup_days: 0,
    max_active_subscriptions: 20,
    batch_limit: 10,
    subscribe_sites: [2, 6],
    give_up_days: 3,
    not_found_cooldown_days: 0,
    fnmusic: {enabled: true, configured: true, playlist_name: 'FN', synced: 5, last_sync: 1700000000, last_error: ''},
    overview: {tracked: 2, library: 1, not_found: 1, fnmusic_synced: 5, last_sync: 1700000000, last_error: ''},
    playlists: [],
    songs: [
      {id: '1', title: 'Track 1', artists: ['A'], album: 'Al', status: 'library', fnmusic_synced: true, playlist_ids: []},
      {id: '2', title: 'Track 2', artists: ['B'], album: 'Al', status: 'not_found', status_label: '未搜到已跳过', playlist_ids: []},
    ],
    downloads: [],
    checks: [],
    status_counts: {library: 1, not_found: 1},
    settings: {downloader: 'QB', save_path: '/dl', library_path: '/lib', transfer_type: 'link', follow_mp: {}},
    downloader_status: {available: true, type: 'qbittorrent'},
  };
  const posts = [];
  const api = {
    get: async path => path.endsWith('page_data') ? pageData : {success: true, song_states: {}, downloads: []},
    post: async path => { posts.push(path); return {success: true, added: 1, fnmusic_synced: 6, reopened: 1}; },
  };
  const render = createPage(Vue).setup({api, pluginId:'QQMusicPlaylistSync'}, {emit:()=>{}});
  await mountedCb();
  await new Promise(resolve => setTimeout(resolve, 0));
  const tree = render();
  const texts = [];
  const buttons = {};
  const visit = node => {
    if (typeof node === 'string' || typeof node === 'number') { texts.push(String(node)); return; }
    if (!node || typeof node !== 'object') return;
    if (node.type === 'button' && node.props?.['aria-label']) buttons[node.props['aria-label']] = node;
    for (const child of [node.children].flat()) visit(child);
  };
  visit(tree);
  const fullText = texts.join(' | ');
  assert.match(fullText, /飞牛歌单已同步 5/);
  assert.match(fullText, /未搜到已跳过 1/);
  assert.match(fullText, /飞牛已同步/);
  assert.match(fullText, /v1\.12\.0/);
  assert.equal(filterSongs(pageData.songs, '', '', 'not_found').length, 1);
  assert.ok(buttons['同步飞牛歌单']);
  assert.ok(buttons['重试未搜到']);
  await buttons['同步飞牛歌单'].props.onClick();
  await buttons['重试未搜到'].props.onClick();
  assert.deepEqual(posts, [
    'plugin/QQMusicPlaylistSync/page_sync_fnmusic',
    'plugin/QQMusicPlaylistSync/page_retry_not_found',
  ]);
});

test('notFoundCount becomes 0 instead of falling back to stale overview.not_found after live update', async () => {
  const {createPage} = await import(`data:text/javascript;base64,${Buffer.from(source).toString('base64')}`);
  let mountedCb;
  const Vue = {
    defineComponent:v=>v,
    ref:v=>({value:v}),
    computed:fn=>({get value(){return fn();}}),
    watch:()=>{},
    onMounted:cb=>{mountedCb=cb;},
    onBeforeUnmount:()=>{},
    h:(type,props,children)=>({type,props,children}),
  };
  const pageData = {
    success: true,
    enabled: true,
    dry_run: false,
    interval_minutes: 60,
    unselected_cleanup_days: 0,
    max_active_subscriptions: 20,
    batch_limit: 10,
    subscribe_sites: [],
    give_up_days: 3,
    not_found_cooldown_days: 0,
    fnmusic: {enabled: false, configured: false, playlist_name: 'FN', synced: 0, last_sync: null, last_error: ''},
    overview: {tracked: 2, library: 1, not_found: 1, fnmusic_synced: 0, last_sync: 1700000000, last_error: ''},
    playlists: [],
    songs: [
      {id: '1', title: 'Track 1', artists: ['A'], album: 'Al', status: 'library', playlist_ids: []},
      {id: '2', title: 'Track 2', artists: ['B'], album: 'Al', status: 'not_found', status_label: '未搜到已跳过', playlist_ids: []},
    ],
    downloads: [],
    checks: [],
    status_counts: {library: 1, not_found: 1},
    settings: {downloader: 'QB', save_path: '/dl', library_path: '/lib', transfer_type: 'link', follow_mp: {}},
    downloader_status: {available: true, type: 'qbittorrent'},
  };
  const api = {
    get: async path => path.endsWith('page_data')
      ? pageData
      : {success: true, song_states: {'2': {status: 'pending', status_label: '待订阅'}}, downloads: [], status_updated_at: 200},
    post: async () => ({success: true}),
  };
  const render = createPage(Vue).setup({api, pluginId:'QQMusicPlaylistSync'}, {emit:()=>{}});
  await mountedCb();
  await new Promise(resolve => setTimeout(resolve, 0));
  const texts = [];
  const buttons = [];
  const visit = node => {
    if (typeof node === 'string' || typeof node === 'number') { texts.push(String(node)); return; }
    if (!node || typeof node !== 'object') return;
    if (node.type === 'button' && node.props?.['aria-label']) buttons.push(node.props['aria-label']);
    for (const child of [node.children].flat()) visit(child);
  };
  visit(render());
  const fullText = texts.join(' | ');
  assert.match(fullText, /未搜到已跳过 0/);
  assert.ok(!buttons.includes('重试未搜到'));
});
