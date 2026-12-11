import dns from 'dns';
dns.setDefaultResultOrder('ipv4first');
import net from 'net';
if (typeof net.setDefaultAutoSelectFamily === 'function') net.setDefaultAutoSelectFamily(false);
import http from 'http';
import tls from 'tls';
import zlib from 'zlib';
import { Transform } from 'stream';

// === СКОРОСТНОЙ ANTI-DPI PROXY DISPATCHER ДЛЯ NODE.JS (DIRECT CIADPI + GZIP) ===
let activeBypassProxy = process.env.RETUBE_BYPASS_PROXY || '';
let activeBypassRoutes = {};
let activeCiadpiPorts = {};
const nativeFetch = globalThis.fetch.bind(globalThis);
const nodeDnsCache = new Map();
let lastBypassErrReport = 0;

function reportBypassNetworkError(reason, host = '') {
  const now = Date.now();
  if (now - lastBypassErrReport < 4000) return;
  lastBypassErrReport = now;
  nativeFetch('http://127.0.0.1:5000/api/bypass/report_error', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ reason: String(reason || 'fetch_err').slice(0, 120), host: String(host || '') })
  }).catch(() => {});
}

function classifyBypassHost(host) {
  const h = String(host || '').toLowerCase().replace(/\.$/, '');
  if (h === 'googlevideo.com' || h.endsWith('.googlevideo.com')) return 'googlevideo';
  if (/(^|\.)(youtube\.com|youtu\.be|ytimg\.com|ggpht\.com|googleapis\.com|googleusercontent\.com)$/.test(h)) return 'youtube';
  if (/(^|\.)(workers\.dev|github\.com|githubusercontent\.com|sponsor\.ajay\.app|returnyoutubedislikeapi\.com|lrclib\.net)$/.test(h)) return 'other';
  return 'direct';
}

function getDirectCiadpiPort(host) {
  const grp = classifyBypassHost(host);
  const strat = activeBypassRoutes[grp];
  if (strat && strat.startsWith('cia_')) {
    const p = Number(activeCiadpiPorts[strat] || 0);
    if (p > 0) return p;
  }
  return 0;
}

async function resolveIpv4Fast(host) {
  if (net.isIPv4(host)) return host;
  const hit = nodeDnsCache.get(host);
  if (hit && Date.now() - hit.ts < 180000) return hit.ip;
  try {
    const res = await dns.promises.lookup(host, { family: 4 });
    if (res?.address) {
      if (nodeDnsCache.size > 400) nodeDnsCache.delete(nodeDnsCache.keys().next().value);
      nodeDnsCache.set(host, { ip: res.address, ts: Date.now() });
      return res.address;
    }
  } catch {}
  return '';
}

function syncBypassRoutesFromFlask() {
  nativeFetch('http://127.0.0.1:5000/api/bypass/status')
    .then(r => r.ok ? r.json() : null)
    .then(st => {
      if (!st) return;
      if (typeof st.proxy_url === 'string') activeBypassProxy = st.proxy_url;
      if (st.routes && typeof st.routes === 'object') activeBypassRoutes = st.routes;
      if (st.ciadpi_ports && typeof st.ciadpi_ports === 'object') activeCiadpiPorts = st.ciadpi_ports;
    })
    .catch(() => {});
}

function createChunkedDecodeTransform() {
  let buf = Buffer.alloc(0);
  let finished = false;
  return new Transform({
    transform(chunk, _enc, cb) {
      if (finished) return cb();
      buf = Buffer.concat([buf, chunk]);
      while (true) {
        const rn = buf.indexOf('\r\n');
        if (rn === -1) break;
        const sizeHex = buf.slice(0, rn).toString('ascii').split(';')[0].trim();
        const chunkSize = parseInt(sizeHex, 16);
        if (Number.isNaN(chunkSize)) { finished = true; break; }
        if (chunkSize === 0) { finished = true; break; }
        if (buf.length < rn + 2 + chunkSize + 2) break;
        this.push(buf.slice(rn + 2, rn + 2 + chunkSize));
        buf = buf.slice(rn + 2 + chunkSize + 2);
      }
      cb();
    }
  });
}

function openTunnelSocket(targetHost, targetPort, proxyUrlStr, signal) {
  return new Promise(async (resolve, reject) => {
    if (signal?.aborted) return reject(Object.assign(new Error('Aborted'), { name: 'AbortError' }));

    const ciaPort = getDirectCiadpiPort(targetHost);
    let targetIp = '';
    if (ciaPort > 0) {
      targetIp = await resolveIpv4Fast(targetHost);
    }

    // 1) ПРЯМОЙ СКОРОСТНОЙ ПУТЬ Node.js -> ciadpi (C) по IPv4 ATYP=0x01 (без Python GIL!)
    if (ciaPort > 0 && targetIp && net.isIPv4(targetIp)) {
      const sock = net.connect({ host: '127.0.0.1', port: ciaPort, noDelay: true });
      let done = false;
      const fail = (err) => {
        if (done) return;
        done = true;
        try { sock.destroy(); } catch {}
        reject(err);
      };
      sock.setTimeout(8000, () => fail(new Error('ciadpi connect timeout')));
      sock.on('error', fail);
      sock.on('connect', () => {
        sock.write(Buffer.from([0x05, 0x01, 0x00]));
        let stage = 0;
        let acc = Buffer.alloc(0);
        const onData = (ch) => {
          acc = Buffer.concat([acc, ch]);
          if (stage === 0) {
            if (acc.length < 2) return;
            if (acc[0] !== 0x05 || acc[1] !== 0x00) return fail(new Error('ciadpi SOCKS5 auth failed'));
            acc = acc.slice(2);
            stage = 1;
            const octs = targetIp.split('.').map(Number);
            const req = Buffer.alloc(10);
            req[0] = 0x05; req[1] = 0x01; req[2] = 0x00; req[3] = 0x01;
            req[4] = octs[0]; req[5] = octs[1]; req[6] = octs[2]; req[7] = octs[3];
            req.writeUInt16BE(targetPort, 8);
            sock.write(req);
          }
          if (stage === 1) {
            if (acc.length < 4) return;
            if (acc[1] !== 0x00) {
              nodeDnsCache.delete(targetHost);
              return fail(new Error('ciadpi SOCKS5 connect refused (' + acc[1] + ')'));
            }
            const atyp = acc[3];
            const need = atyp === 0x01 ? 10 : (atyp === 0x04 ? 22 : (acc.length >= 5 ? 7 + acc[4] : 999));
            if (acc.length < need) return;
            sock.removeListener('data', onData);
            sock.setTimeout(0);
            done = true;
            resolve(sock);
          }
        };
        sock.on('data', onData);
      });
      return;
    }

    // 2) Запасной путь через HTTP CONNECT (Python SmartRouterProxy / Custom Proxy)
    const pUrl = new URL(proxyUrlStr);
    const sock = net.connect({ host: pUrl.hostname || '127.0.0.1', port: Number(pUrl.port) || 8080, noDelay: true });
    let done = false;
    const fail = (err) => {
      if (done) return;
      done = true;
      try { sock.destroy(); } catch {}
      reject(err);
    };
    sock.setTimeout(10000, () => fail(new Error('Proxy connect timeout')));
    sock.on('error', fail);
    sock.on('connect', () => {
      sock.write(`CONNECT ${targetHost}:${targetPort} HTTP/1.1\r\nHost: ${targetHost}:${targetPort}\r\n\r\n`);
      let cBuf = Buffer.alloc(0);
      const onConnectData = (chunk) => {
        cBuf = Buffer.concat([cBuf, chunk]);
        const idx = cBuf.indexOf('\r\n\r\n');
        if (idx === -1) return;
        sock.removeListener('data', onConnectData);
        const statusLine = cBuf.slice(0, idx).toString('latin1').split('\r\n')[0];
        if (!statusLine.includes(' 200 ')) {
          return fail(new Error('Proxy CONNECT failed: ' + statusLine));
        }
        sock.setTimeout(0);
        done = true;
        resolve(sock);
      };
      sock.on('data', onConnectData);
    });
  });
}

async function proxiedHttpsFetch(urlObj, init = {}, proxyUrlStr = '', depth = 0) {
  const targetHost = urlObj.hostname;
  const targetPort = Number(urlObj.port) || 443;
  const signal = init.signal;
  const rawSock = await openTunnelSocket(targetHost, targetPort, proxyUrlStr, signal);

  return new Promise((resolve, reject) => {
    let tlsSock = null;
    let settled = false;

    const onAbort = () => {
      try { tlsSock?.destroy(); } catch {}
      try { rawSock.destroy(); } catch {}
      if (!settled) {
        settled = true;
        reject(Object.assign(new Error('Aborted'), { name: 'AbortError' }));
      }
    };
    if (signal) signal.addEventListener('abort', onAbort, { once: true });

    const fail = (err) => {
      if (signal) signal.removeEventListener('abort', onAbort);
      try { tlsSock?.destroy(); } catch {}
      try { rawSock.destroy(); } catch {}
      if (!settled) {
        settled = true;
        reject(err);
      }
    };

    tlsSock = tls.connect({
      socket: rawSock,
      servername: targetHost,
      ALPNProtocols: ['http/1.1']
    });
    tlsSock.setTimeout(18000, () => fail(new Error('Upstream TLS/read timeout')));
    tlsSock.on('error', fail);
    tlsSock.on('secureConnect', async () => {
      try {
        const method = (init.method || 'GET').toUpperCase();
        const hdrs = new Headers(init.headers || {});
        hdrs.set('Host', urlObj.host);
        hdrs.set('Connection', 'close');
        // Для API/HTML/JSON включаем gzip (в 5-8x быстрее!), для медиа-потоков оставляем identity
        const isMedia = targetHost.endsWith('.googlevideo.com') || targetHost.endsWith('.ytimg.com') || targetHost.endsWith('.ggpht.com') || targetHost.endsWith('.googleusercontent.com');
        hdrs.set('Accept-Encoding', isMedia ? 'identity' : 'gzip, deflate');

        let bodyBuf = null;
        if (init.body !== undefined && init.body !== null) {
          if (typeof init.body === 'string') bodyBuf = Buffer.from(init.body, 'utf8');
          else if (Buffer.isBuffer(init.body)) bodyBuf = init.body;
          else if (init.body instanceof ArrayBuffer) bodyBuf = Buffer.from(init.body);
          else if (ArrayBuffer.isView(init.body)) bodyBuf = Buffer.from(init.body.buffer, init.body.byteOffset, init.body.byteLength);
          else bodyBuf = Buffer.from(String(init.body), 'utf8');
          if (!hdrs.has('Content-Length')) hdrs.set('Content-Length', String(bodyBuf.length));
        }

        const pathWithQuery = (urlObj.pathname || '/') + (urlObj.search || '');
        let reqHead = `${method} ${pathWithQuery} HTTP/1.1\r\n`;
        hdrs.forEach((v, k) => { reqHead += `${k}: ${v}\r\n`; });
        reqHead += '\r\n';
        tlsSock.write(reqHead);
        if (bodyBuf && bodyBuf.length) tlsSock.write(bodyBuf);

        let hBuf = Buffer.alloc(0);
        const onRespHead = (d) => {
          hBuf = Buffer.concat([hBuf, d]);
          const hEnd = hBuf.indexOf('\r\n\r\n');
          if (hEnd === -1) return;
          tlsSock.removeListener('data', onRespHead);
          tlsSock.pause();

          const rawHead = hBuf.slice(0, hEnd).toString('latin1');
          const restBody = hBuf.slice(hEnd + 4);
          const hLines = rawHead.split('\r\n');
          const mStatus = hLines[0].match(/^HTTP\/\d\.\d\s+(\d+)\s*(.*)$/);
          const status = mStatus ? parseInt(mStatus[1], 10) : 200;
          const statusText = mStatus ? mStatus[2] : 'OK';
          const respHeaders = new Headers();
          for (let i = 1; i < hLines.length; i++) {
            const c = hLines[i].indexOf(':');
            if (c > 0) {
              const k = hLines[i].slice(0, c).trim();
              const v = hLines[i].slice(c + 1).trim();
              try { respHeaders.append(k, v); } catch {}
            }
          }

          const loc = respHeaders.get('location');
          if (loc && [301, 302, 303, 307, 308].includes(status) && depth < 5 && init.redirect !== 'manual') {
            if (signal) signal.removeEventListener('abort', onAbort);
            try { tlsSock.destroy(); } catch {}
            try { rawSock.destroy(); } catch {}
            const nextUrl = new URL(loc, urlObj);
            const nextInit = { ...init };
            if (status === 303 || ((status === 301 || status === 302) && method === 'POST')) {
              nextInit.method = 'GET';
              delete nextInit.body;
            }
            settled = true;
            resolve(proxiedHttpsFetch(nextUrl, nextInit, proxyUrlStr, depth + 1));
            return;
          }

          const pass = new Readable({
            read() {},
            destroy(err, cb) {
              try { tlsSock?.destroy(); } catch {}
              try { rawSock.destroy(); } catch {}
              cb(err);
            }
          });
          if (restBody.length) pass.push(restBody);
          tlsSock.on('data', (c) => pass.push(c));
          tlsSock.on('end', () => pass.push(null));
          tlsSock.on('error', (e) => pass.destroy(e));
          tlsSock.resume();

          let outStream = pass;
          const isChunked = /chunked/i.test(respHeaders.get('transfer-encoding') || '');
          respHeaders.delete('transfer-encoding');
          if (isChunked) {
            const dec = createChunkedDecodeTransform();
            outStream.pipe(dec);
            outStream = dec;
          }

          const ce = (respHeaders.get('content-encoding') || '').toLowerCase();
          if (ce.includes('gzip')) {
            respHeaders.delete('content-encoding');
            respHeaders.delete('content-length');
            const gz = zlib.createGunzip();
            outStream.pipe(gz);
            outStream = gz;
          } else if (ce.includes('deflate')) {
            respHeaders.delete('content-encoding');
            respHeaders.delete('content-length');
            const inf = zlib.createInflate();
            outStream.pipe(inf);
            outStream = inf;
          }

          const webBody = (status === 204 || status === 304 || method === 'HEAD')
            ? null
            : Readable.toWeb(outStream);

          if (signal) signal.removeEventListener('abort', onAbort);
          settled = true;
          resolve(new Response(webBody, { status, statusText, headers: respHeaders }));
        };
        tlsSock.on('data', onRespHead);
      } catch (e) {
        fail(e);
      }
    });
  });
}

async function retubeSmartFetch(input, init) {
  let urlStr = '';
  let reqInit = init ? { ...init } : {};
  if (typeof input === 'string') {
    urlStr = input;
  } else if (input instanceof URL) {
    urlStr = input.toString();
  } else if (input && typeof input === 'object' && input.url) {
    urlStr = input.url;
    if (!reqInit.method && input.method) reqInit.method = input.method;
    if (!reqInit.headers && input.headers) reqInit.headers = input.headers;
    if (!reqInit.signal && input.signal) reqInit.signal = input.signal;
    if (reqInit.body === undefined && input.body) {
      reqInit.body = await input.arrayBuffer();
    }
  }

  let uObj = null;
  try { uObj = new URL(urlStr); } catch {}

  const isLocal = !uObj || uObj.hostname === '127.0.0.1' || uObj.hostname === 'localhost';
  if (!isLocal && activeBypassProxy && uObj.protocol === 'https:') {
    try {
      return await proxiedHttpsFetch(uObj, reqInit, activeBypassProxy, 0);
    } catch (err) {
      if (err?.name !== 'AbortError') {
        console.error('[BYPASS-NODE] proxy fetch err:', uObj.hostname, err?.message || err);
        reportBypassNetworkError(err?.message || 'proxy_err', uObj?.hostname || '');
      }
      throw err;
    }
  }

  try {
    return await nativeFetch(input, init);
  } catch (err) {
    if (!isLocal && err?.name !== 'AbortError') {
      console.error('[BYPASS-NODE] direct fetch err:', uObj?.hostname || urlStr, err?.cause?.code || err?.message || err);
      reportBypassNetworkError(err?.cause?.code || err?.message || 'direct_err', uObj?.hostname || '');
    }
    throw err;
  }
}
globalThis.fetch = retubeSmartFetch;
import express from 'express';
import { Readable } from 'stream';
import { execFile, spawn } from 'child_process';
import fs from 'fs';
import os from 'os';
import path from 'path';
import { promisify } from 'util';
import { Innertube, UniversalCache, ClientType, Platform, Log } from 'youtubei.js';
if (Log?.setLevel && Log?.Level) Log.setLevel(Log.Level.NONE);

const execFileAsync = promisify(execFile);

// Расшифровка потоков youtubei.js напрямую в RAM (без запуска yt-dlp)
if (Platform?.shim) {
  Platform.shim.fetch = retubeSmartFetch;
  Platform.shim.eval = async (data, env) => {
    const properties = [];
    if (env.n) properties.push(`n: exportedVars.nFunction(${JSON.stringify(env.n)})`);
    if (env.sig) properties.push(`sig: exportedVars.sigFunction(${JSON.stringify(env.sig)})`);
    const code = `${data.output}\nreturn { ${properties.join(', ')} }`;
    return new Function(code)();
  };
}

const app = express();
const PORT = 3000;

app.use(express.static('public'));
app.use(express.json());

app.post('/api/internal/proxy', (req, res) => {
  activeBypassProxy = String(req.body?.proxyUrl || '').trim();
  if (req.body?.routes && typeof req.body.routes === 'object') activeBypassRoutes = req.body.routes;
  if (req.body?.ciadpiPorts && typeof req.body.ciadpiPorts === 'object') activeCiadpiPorts = req.body.ciadpiPorts;
  const directInfo = Object.entries(activeCiadpiPorts).map(([k, p]) => `${k}:${p}`).join(',');
  console.log('[MYTUBE] Bypass updated:', activeBypassProxy || 'DIRECT', directInfo ? `direct-C[${directInfo}]` : '');
  if (!ytPublicReady) initYouTubeLoop();
  res.json({ ok: true, proxyUrl: activeBypassProxy });
});

const nodeImgCache = new Map();
app.get('/api/img_proxy', async (req, res) => {
  const raw = String(req.query.url || '');
  try {
    const u = new URL(raw);
    if (!/(^|\.)(ytimg\.com|ggpht\.com|googleusercontent\.com)$/i.test(u.hostname)) {
      return res.status(403).end();
    }
    const hit = nodeImgCache.get(raw);
    if (hit && Date.now() - hit.ts < 30 * 60 * 1000) {
      res.setHeader('Content-Type', hit.ct);
      res.setHeader('Cache-Control', 'public, max-age=86400');
      return res.end(hit.buf);
    }
    const r = await fetch(u.toString(), { headers: { 'User-Agent': 'Mozilla/5.0' } });
    if (!r.ok) return res.status(r.status).end();
    const ct = r.headers.get('content-type') || 'image/jpeg';
    const buf = Buffer.from(await r.arrayBuffer());
    if (buf.length > 0 && buf.length <= 300000) {
      if (nodeImgCache.size >= 200) nodeImgCache.delete(nodeImgCache.keys().next().value);
      nodeImgCache.set(raw, { buf, ct, ts: Date.now() });
    }
    res.setHeader('Content-Type', ct);
    res.setHeader('Cache-Control', 'public, max-age=86400');
    res.end(buf);
  } catch {
    res.status(502).end();
  }
});


app.use('/api', async (req, res, next) => {
  const openPaths = ['/internal/', '/img_proxy', '/offline', '/download', '/perf', '/stream/'];
  if (openPaths.some(p => req.path.startsWith(p))) return next();

  if (!ytPublicReady || !ytPublic) {
    if (typeof initYouTubeLoop === 'function') initYouTubeLoop();
    const deadline = Date.now() + 12000;
    while ((!ytPublicReady || !ytPublic) && Date.now() < deadline) {
      await new Promise(r => setTimeout(r, 150));
    }
  }
  if (!ytPublicReady || !ytPublic) {
    return res.status(503).json({
      error: ytInitErr ? ('YouTube connecting via bypass (' + ytInitErr + ')...') : 'Connecting to YouTube...'
    });
  }

  const authOnly = ['/subscriptions', '/history', '/profile', '/subscribe', '/watchlater'];
  if ((!ytAuthReady || !ytAuth) && authOnly.some(p => req.path === p)) {
    if (ytAuthInitPromise) {
      await Promise.race([ytAuthInitPromise.catch(() => {}), new Promise(r => setTimeout(r, 8000))]);
    }
    if (!ytAuthReady || !ytAuth) {
      const msg = authPendingInfo
        ? ('Sign in required on PC: open ' + authPendingInfo.url + ' and enter code ' + authPendingInfo.code)
        : 'Connecting Google account...';
      return res.status(503).json({ error: msg });
    }
  }
  return next();
});

let ytAuth;
let ytPublic;
let ytFast;
let ytVr;
const streamCache = new Map();
const preloadedChunkCache = new Map();
const readAheadCache = new Map();
let activeVideoRequests = 0;

let ytPublicReady = false;
let ytAuthReady = false;
let ytAuthInitPromise = null;
let ytInitErr = '';
let authPendingInfo = null;

function readRetubeCookieHeader() {
  try {
    const p = typeof findRetubeCookiesFile === 'function' ? findRetubeCookiesFile() : null;
    if (!p) return '';
    const lines = fs.readFileSync(p, 'utf8').split(/\r?\n/);
    const pairs = [];
    let hasAuth = false;
    for (const line of lines) {
      if (!line || line.startsWith('#')) continue;
      const cols = line.split('\t');
      if (cols.length < 7) continue;
      const dom = cols[0].toLowerCase();
      if (!dom.includes('youtube.com') && !dom.includes('google.com')) continue;
      const name = cols[5].trim();
      const val = cols[6].trim();
      if (!name || !val) continue;
      if (name === 'SAPISID' || name === '__Secure-3PAPISID' || name === 'SID') hasAuth = true;
      pairs.push(`${name}=${val}`);
    }
    return hasAuth ? pairs.join('; ') : '';
  } catch {
    return '';
  }
}

async function initYouTube() {
  ytInitErr = '';
  const tasks = [];

  if (!ytPublic) {
    tasks.push(
      Innertube.create({
        fetch: retubeSmartFetch,
        cache: new UniversalCache(true, './.cache_pub'),
        generate_session_locally: true
      }).then((inst) => {
        ytPublic = inst;
        ytPublicReady = true;
        console.log('[MYTUBE] ytPublic ready');
      })
    );
  }

  if (!ytVr) {
    const vrType = ClientType.ANDROID_VR || ClientType.IOS || ClientType.ANDROID;
    if (vrType) {
      Innertube.create({
        fetch: retubeSmartFetch,
        client_type: vrType,
        cache: new UniversalCache(true, './.cache_vr'),
        generate_session_locally: true
      }).then((inst) => {
        ytVr = inst;
        console.log('[MYTUBE] ytVr ready (' + vrType + ')');
      }).catch(() => {});
    }
  }

  if (!ytFast) {
    const fastType = ClientType.WEB_EMBEDDED || ClientType.IOS || ClientType.MWEB;
    if (fastType) {
      Innertube.create({
        fetch: retubeSmartFetch,
        client_type: fastType,
        cache: new UniversalCache(true, './.cache_fast'),
        generate_session_locally: true
      }).then((inst) => {
        ytFast = inst;
        console.log('[MYTUBE] ytFast ready (' + fastType + ')');
      }).catch(() => {});
    }
  }

  if (!ytAuth) {
    const cookieHdr = readRetubeCookieHeader();
    const authTask = (async () => {
      if (cookieHdr) {
        try {
          const inst = await Innertube.create({
            fetch: retubeSmartFetch,
            cookie: cookieHdr,
            cache: new UniversalCache(true, './.cache_cookie'),
            generate_session_locally: true
          });
          ytAuth = inst;
          authPendingInfo = null;
          ytAuthReady = true;
          console.log('[MYTUBE] Google auth OK (ReTube cookies, WEB client)');
          syncAccountSets(true).catch(() => {});
          return;
        } catch (e) {
          console.error('[MYTUBE] Cookie auth failed, falling back to TV OAuth:', e?.message || e);
        }
      }

      ytAuth = await Innertube.create({
        fetch: retubeSmartFetch,
        client_type: ClientType.TV,
        cache: new UniversalCache(true, './.cache'),
        generate_session_locally: true
      });

      ytAuth.session.on('auth-pending', (data) => {
        authPendingInfo = { url: data.verification_url, code: data.user_code };
      });

      ytAuth.session.on('auth', () => {
        authPendingInfo = null;
        ytAuthReady = true;
        console.log('[MYTUBE] Google auth OK');
        ytAuth.session.oauth.cacheCredentials();
        syncAccountSets(true).catch(() => {});
      });

      ytAuth.session.on('update-credentials', () => {
        ytAuth.session.oauth.cacheCredentials();
      });

      ytAuth.session.signIn().then(() => {
        authPendingInfo = null;
        ytAuthReady = true;
        syncAccountSets(true).catch(() => {});
      }).catch((e) => {
        console.error('[MYTUBE] Auth signIn error:', e?.message || e);
      });
    })();
    ytAuthInitPromise = authTask;
    tasks.push(authTask.catch(() => {}));
  }

  if (tasks.length) {
    await Promise.allSettled(tasks);
  }
}

function fixUrl(u) {
  if (!u || typeof u !== 'string') return '';
  const full = u.startsWith('//') ? 'https:' + u : u;
  if (activeBypassProxy && /^https:\/\/[^/]+(ytimg\.com|ggpht\.com|googleusercontent\.com)\//i.test(full)) {
    return '/api/img_proxy?url=' + encodeURIComponent(full);
  }
  return full;
}

function getText(obj) {
  if (!obj) return '';
  if (typeof obj === 'string') return obj;
  if (obj.text) return obj.text;
  if (obj.simpleText) return obj.simpleText;
  if (Array.isArray(obj.runs)) return obj.runs.map(r => r.text).join('');
  return '';
}

function formatCount(num) {
  if (!num && num !== 0) return '';
  const n = Number(num);
  if (isNaN(n)) return String(num);
  if (n >= 1_000_000) return (n / 1_000_000).toFixed(1).replace(/\.0$/, '') + 'M';
  if (n >= 1_000) return (n / 1_000).toFixed(1).replace(/\.0$/, '') + 'K';
  return String(n);
}

function bestThumb(thumbs, id) {
  if (Array.isArray(thumbs) && thumbs.length) {
    const sorted = [...thumbs].sort((a, b) => (b.width || 0) - (a.width || 0));
    if (sorted[0]?.width >= 600 && sorted[0]?.url) return fixUrl(sorted[0].url);
  }
  return id ? fixUrl(`https://i.ytimg.com/vi/${id}/hq720.jpg`) : '';
}

function bestAnyThumb(thumbs) {
  if (Array.isArray(thumbs) && thumbs.length) {
    const sorted = [...thumbs].sort((a, b) => (b.width || 0) - (a.width || 0));
    if (sorted[0]?.url) return fixUrl(sorted[0].url);
  }
  return '';
}

const playlistThumbCache = new Map();
async function resolvePlaylistThumb(plId) {
  const hit = playlistThumbCache.get(plId);
  if (hit && Date.now() - hit.ts < 10 * 60 * 1000) return hit.url;
  let url = '';
  try {
    const browseId = plId.startsWith('VL') ? plId : 'VL' + plId;
    const r = await ytAuth.actions.execute('/browse', { browseId });
    const vids = extractRawVideos(r.data);
    if (vids.length) url = vids[0].thumb || `https://i.ytimg.com/vi/${vids[0].id}/hqdefault.jpg`;
  } catch {}
  playlistThumbCache.set(plId, { ts: Date.now(), url });
  return url;
}

function bestAvatar(thumbs) {
  if (Array.isArray(thumbs) && thumbs.length) {
    const sorted = [...thumbs].sort((a, b) => (b.width || 0) - (a.width || 0));
    return fixUrl(sorted[0]?.url || '');
  }
  return '';
}

function extractRawVideos(node, list = []) {
  if (!node || typeof node !== 'object') return list;
  if (Array.isArray(node)) {
    for (const item of node) extractRawVideos(item, list);
    return list;
  }

  if (node.tileRenderer) {
    const t = node.tileRenderer;
    const id = t.contentId || t.onSelectCommand?.watchEndpoint?.videoId;
    if (id && id.length === 11 && t.contentType !== 'TILE_CONTENT_TYPE_CHANNEL') {
      const meta = t.metadata?.tileMetadataRenderer;
      const header = t.header?.tileHeaderRenderer;
      const title = getText(meta?.title);
      const lines = (meta?.lines || [])
        .map(l => (l.lineRenderer?.items || []).map(i => getText(i.lineItemRenderer?.text)).filter(Boolean).join(' • '))
        .filter(Boolean);
      const duration = getText(header?.thumbnailOverlays?.[0]?.thumbnailOverlayTimeStatusRenderer?.text);

      if (title) {
        const isShort = Boolean(
          t.onSelectCommand?.reelWatchEndpoint ||
          /shorts/i.test(t.style || '') ||
          /shorts/i.test(t.contentType || '') ||
          /shorts/i.test(header?.style || '') ||
          /shorts/i.test(duration || '')
        );
        list.push({
          id, title,
          author: lines[0] || '',
          channelId: '',
          views: lines[1] || '',
          published: lines[2] || '',
          avatar: '',
          thumb: bestThumb(header?.thumbnail?.thumbnails, id),
          duration: isShort ? 'Shorts' : duration,
          isShort
        });
      }
    }
    return list;
  }

  if (node.videoRenderer || node.gridVideoRenderer || node.playlistVideoRenderer) {
    const v = node.videoRenderer || node.gridVideoRenderer || node.playlistVideoRenderer;
    const id = v.videoId;
    const title = getText(v.title);
    if (id && title) {
      const avatar = bestAvatar(
        v.channelThumbnailSupportedRenderers?.channelThumbnailWithLinkRenderer?.thumbnail?.thumbnails ||
        v.avatar?.decoratedAvatarViewModel?.avatar?.avatarViewModel?.image?.sources
      );
      const channelId =
        v.ownerText?.runs?.[0]?.navigationEndpoint?.browseEndpoint?.browseId ||
        v.longBylineText?.runs?.[0]?.navigationEndpoint?.browseEndpoint?.browseId ||
        v.shortBylineText?.runs?.[0]?.navigationEndpoint?.browseEndpoint?.browseId || '';
      list.push({
        id, title,
        author: getText(v.ownerText || v.longBylineText || v.shortBylineText),
        channelId,
        views: getText(v.shortViewCountText || v.viewCountText),
        published: getText(v.publishedTimeText),
        avatar,
        thumb: bestThumb(v.thumbnail?.thumbnails, id),
        duration: getText(v.lengthText),
        isShort: Boolean(v.navigationEndpoint?.reelWatchEndpoint || /shorts/i.test(getText(v.lengthText)))
      });
    }
    return list;
  }

  if (node.reelItemRenderer || node.shortsLockupViewModel) {
    const s = node.reelItemRenderer || node.shortsLockupViewModel;
    const id = s.videoId || s.onTap?.innertubeCommand?.reelWatchEndpoint?.videoId;
    const title = getText(s.headline) || s.overlayMetadata?.primaryText?.content || '';
    if (id && id.length === 11 && title) {
      list.push({
        id, title,
        author: '',
        channelId: '',
        views: getText(s.viewCountText) || s.overlayMetadata?.secondaryText?.content || '',
        published: '',
        avatar: '',
        thumb: bestThumb(s.thumbnail?.thumbnails || s.thumbnail?.sources, id),
        duration: 'Shorts',
        isShort: true
      });
    }
    return list;
  }

  if (node.lockupViewModel && node.lockupViewModel.contentType === 'LOCKUP_CONTENT_TYPE_VIDEO') {
    const l = node.lockupViewModel;
    const id = l.contentId;
    const title = l.metadata?.lockupMetadataViewModel?.title?.content || '';
    if (id && id.length === 11 && title) {
      const rows = l.metadata?.lockupMetadataViewModel?.metadata?.contentMetadataViewModel?.metadataRows || [];
      const author = rows[0]?.metadataParts?.[0]?.text?.content || '';
      const views = rows[1]?.metadataParts?.[0]?.text?.content || '';
      const published = rows[1]?.metadataParts?.[1]?.text?.content || '';
      const thumb = bestThumb(l.contentImage?.thumbnailViewModel?.image?.sources, id);
      const dur = l.contentImage?.thumbnailViewModel?.overlays?.[0]?.thumbnailOverlayBadgeViewModel?.thumbnailBadges?.[0]?.thumbnailBadgeViewModel?.text || '';
      list.push({ id, title, author, channelId: '', views, published, avatar: '', thumb, duration: dur });
    }
    return list;
  }

  for (const key of Object.keys(node)) extractRawVideos(node[key], list);
  return list;
}

function extractRawPlaylists(node, list = []) {
  if (!node || typeof node !== 'object') return list;
  if (Array.isArray(node)) {
    for (const item of node) extractRawPlaylists(item, list);
    return list;
  }

  if (node.tileRenderer && (node.tileRenderer.contentType === 'TILE_CONTENT_TYPE_PLAYLIST' || node.tileRenderer.onSelectCommand?.browseEndpoint?.browseId?.startsWith('VL'))) {
    const t = node.tileRenderer;
    const rawId = t.contentId || t.onSelectCommand?.browseEndpoint?.browseId || '';
    const id = rawId.replace(/^VL/, '');
    const meta = t.metadata?.tileMetadataRenderer;
    const header = t.header?.tileHeaderRenderer;
    const title = getText(meta?.title);
    const count = getText(header?.thumbnailOverlays?.[0]?.thumbnailOverlaySidePanelRenderer?.text) ||
                  getText(meta?.lines?.[0]?.lineRenderer?.items?.[0]?.lineItemRenderer?.text);
    const thumb = bestAnyThumb(header?.thumbnail?.thumbnails || t.thumbnail?.thumbnails);
    if (id && title) list.push({ id, title, count, thumb });
    return list;
  }

  if (node.gridPlaylistRenderer || node.playlistRenderer) {
    const p = node.gridPlaylistRenderer || node.playlistRenderer;
    const id = p.playlistId;
    const title = getText(p.title);
    if (id && title) {
      list.push({
        id,
        title,
        count: getText(p.videoCountShortText || p.videoCountText),
        thumb: bestAnyThumb(p.thumbnail?.thumbnails || p.thumbnails?.[0]?.thumbnails || p.sidebarThumbnails?.[0]?.thumbnails)
      });
    }
    return list;
  }

  if (node.lockupViewModel && node.lockupViewModel.contentType === 'LOCKUP_CONTENT_TYPE_PLAYLIST') {
    const l = node.lockupViewModel;
    const id = l.contentId;
    const title = l.metadata?.lockupMetadataViewModel?.title?.content || '';
    const thumb = bestAnyThumb(l.contentImage?.collectionThumbnailViewModel?.primaryThumbnail?.thumbnailViewModel?.image?.sources || l.contentImage?.thumbnailViewModel?.image?.sources);
    const count = l.contentImage?.collectionThumbnailViewModel?.primaryThumbnail?.thumbnailViewModel?.overlays?.[0]?.thumbnailOverlayBadgeViewModel?.thumbnailBadges?.[0]?.thumbnailBadgeViewModel?.text || '';
    if (id && title) list.push({ id, title, count, thumb });
    return list;
  }

  for (const key of Object.keys(node)) extractRawPlaylists(node[key], list);
  return list;
}

function uniqueById(items) {
  const seen = new Set();
  return items.filter(v => {
    if (!v.id || seen.has(v.id)) return false;
    seen.add(v.id);
    return true;
  });
}

const videoDataCache = new Map();

let gvReqSeq = 1;

function extractClenFromUrl(urlStr) {
  try {
    const m = String(urlStr || '').match(/[?&]clen=(\d+)/);
    if (m) return parseInt(m[1], 10) || 0;
  } catch {}
  return 0;
}

function buildGooglevideoRangeRequest(entry, start, end) {
  const headers = { ...entry.headers };
  delete headers['Accept-Encoding'];
  delete headers['Range'];
  delete headers['range'];
  const isGV = /googlevideo\.com\/videoplayback/i.test(entry.url || '');
  if (isGV) {
    try {
      const u = new URL(entry.url);
      u.searchParams.set('range', `${start}-${end}`);
      u.searchParams.set('rn', String(gvReqSeq++));
      if (!u.searchParams.has('rbuf')) u.searchParams.set('rbuf', '0');
      return { url: u.toString(), headers, useQueryRange: true };
    } catch {}
  }
  headers['Range'] = `bytes=${start}-${end}`;
  return { url: entry.url, headers, useQueryRange: false };
}

function cacheStream(key, url, headers, size = 0) {
  if (streamCache.size > 500) {
    const first = streamCache.keys().next().value;
    streamCache.delete(first);
  }
  const realSize = Number(size) || extractClenFromUrl(url) || 0;
  streamCache.set(key, { url, headers: headers || {}, size: realSize });
  return `/api/stream/${encodeURIComponent(key)}`;
}

// Неблокирующая фоновая докачка следующего 4 МБ чанка в RAM (для нативного плеера)
function prefetchNextChunk(key, entry, nextStart) {
  if (!entry || nextStart < 0) return;
  if (entry.size > 0 && nextStart >= entry.size) return;
  const cacheKey = `${key}@${nextStart}`;
  const existing = readAheadCache.get(cacheKey);
  if (existing && Date.now() - existing.ts < 3 * 60 * 1000) return;

  const NEXT_CHUNK = 4 * 1024 * 1024;
  const maxEnd = entry.size > 0 ? entry.size - 1 : Infinity;
  const end = Math.min(nextStart + NEXT_CHUNK - 1, maxEnd);
  if (end < nextStart) return;

  const ac = new AbortController();
  const timer = setTimeout(() => ac.abort(), 10000);
  const reqObj = buildGooglevideoRangeRequest(entry, nextStart, end);

  if (readAheadCache.size >= 6) {
    readAheadCache.delete(readAheadCache.keys().next().value);
  }
  readAheadCache.set(cacheKey, { pending: true, ts: Date.now() });

  fetch(reqObj.url, { headers: reqObj.headers, signal: ac.signal })
    .then(async (r) => {
      if (!r.ok && r.status !== 206) { readAheadCache.delete(cacheKey); return; }
      const buf = Buffer.from(await r.arrayBuffer());
      if (!buf.length) { readAheadCache.delete(cacheKey); return; }
      let total = entry.size || 0;
      const cr = r.headers.get('content-range');
      if (cr) {
        const m = cr.match(/\/(\d+)/);
        if (m) total = parseInt(m[1], 10);
      }
      readAheadCache.set(cacheKey, {
        buf,
        start: nextStart,
        end: nextStart + buf.length - 1,
        total,
        contentType: r.headers.get('content-type') || 'application/octet-stream',
        ts: Date.now()
      });
    })
    .catch(() => { readAheadCache.delete(cacheKey); })
    .finally(() => clearTimeout(timer));
}

const streamLogCounts = new Map();

function startPrefixWarm(proxyUrl, targetBytes = 1048576) {
  if (!proxyUrl || !proxyUrl.startsWith('/api/stream/')) return null;
  const key = decodeURIComponent(proxyUrl.slice('/api/stream/'.length));
  const hit = preloadedChunkCache.get(key);
  if (hit && !hit.failed && Date.now() - hit.ts < 4 * 60 * 1000) return hit;
  const entry = streamCache.get(key);
  if (!entry) return null;

  const ac = new AbortController();
  const timer = setTimeout(() => ac.abort(), 10000);
  const maxEnd = entry.size > 0 ? Math.min(targetBytes - 1, entry.size - 1) : (targetBytes - 1);
  const reqObj = buildGooglevideoRangeRequest(entry, 0, Math.max(0, maxEnd));

  const state = {
    chunks: [],
    received: 0,
    buf: null,
    done: false,
    failed: false,
    total: entry.size || 0,
    targetBytes: maxEnd + 1,
    contentType: 'application/octet-stream',
    ts: Date.now(),
    waiters: [],
    httpStatus: 0,
    headerOk: null,
    headerWaiters: []
  };

  const notifyWaiters = () => {
    if (!state.waiters.length) return;
    const keep = [];
    for (const w of state.waiters) {
      if (state.done || state.failed || state.received >= w.need) w.resolve();
      else keep.push(w);
    }
    state.waiters = keep;
  };

  const resolveHeader = (ok) => {
    if (state.headerOk !== null) return;
    state.headerOk = ok;
    for (const fn of state.headerWaiters) fn(ok);
    state.headerWaiters = [];
  };

  state.waitHeader = () => state.headerOk !== null
    ? Promise.resolve(state.headerOk)
    : new Promise(r => state.headerWaiters.push(r));

  state.waitForBytes = (need) => {
    if (state.done || state.failed || state.received >= need) return Promise.resolve();
    return new Promise(r => state.waiters.push({ need, resolve: r }));
  };

  state.slice = (start, end) => {
    if (state.buf) return state.buf.subarray(start, end + 1);
    const merged = Buffer.concat(state.chunks, state.received);
    return merged.subarray(start, end + 1);
  };

  if (preloadedChunkCache.size >= 24) {
    preloadedChunkCache.delete(preloadedChunkCache.keys().next().value);
  }
  preloadedChunkCache.set(key, state);

  (async () => {
    try {
      let r = await fetch(reqObj.url, { headers: reqObj.headers, signal: ac.signal });
      if (!r.ok && r.status !== 206 && reqObj.useQueryRange) {
        const fbH = { ...entry.headers };
        delete fbH['Accept-Encoding'];
        fbH['Range'] = `bytes=0-${Math.max(0, maxEnd)}`;
        r = await fetch(entry.url, { headers: fbH, signal: ac.signal });
      }
      const ok = r.status === 200 || r.status === 206;
      if (!ok) {
        state.httpStatus = r.status;
        state.failed = true;
        resolveHeader(false);
        preloadedChunkCache.delete(key);
        notifyWaiters();
        return;
      }
      state.contentType = r.headers.get('content-type') || 'application/octet-stream';
      const cr = r.headers.get('content-range');
      if (cr) {
        const m = cr.match(/\/(\d+)/);
        if (m) state.total = parseInt(m[1], 10);
      }
      if (state.total > 0 && !entry.size) entry.size = state.total;
      resolveHeader(true);

      if (r.body) {
        for await (const chunk of r.body) {
          const b = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk);
          state.chunks.push(b);
          state.received += b.length;
          notifyWaiters();
        }
      }
      state.buf = Buffer.concat(state.chunks, state.received);
      state.chunks = [];
      state.done = true;
      if (!state.buf.length) {
        state.failed = true;
        preloadedChunkCache.delete(key);
      }
      notifyWaiters();
    } catch {
      state.failed = true;
      resolveHeader(false);
      preloadedChunkCache.delete(key);
      notifyWaiters();
    } finally {
      clearTimeout(timer);
    }
  })();

  return state;
}

function logStreamPerf(key, mode, start, len, ms) {
  const n = (streamLogCounts.get(key) || 0) + 1;
  if (streamLogCounts.size > 200) streamLogCounts.clear();
  streamLogCounts.set(key, n);
  if (n <= 3) {
    console.log(`[PERF] stream ${key} [${mode}] bytes=${start}-${start + len - 1} (${Math.round(len / 1024)}KB) in ${ms}ms`);
  }
}

// Скоростной прокси видео и аудио (Progressive 1MB RAM-буфер + &range= для GGC)
app.get('/api/stream/:key', async (req, res) => {
  const tReq = Date.now();
  const key = req.params.key;
  const entry = streamCache.get(key);
  if (!entry) return res.status(404).end();

  let start = 0;
  let reqEnd = null;
  if (req.headers.range) {
    const m = req.headers.range.match(/bytes=(\d+)-(\d*)/);
    if (m) {
      start = parseInt(m[1], 10);
      if (m[2]) reqEnd = parseInt(m[2], 10);
    }
  }

  // Если Shaka делает стартовый init-запрос (0..64KB) на непрогретый поток —
  // сразу открываем одно 1MB (или 256KB для аудио) потоковое соединение: init отдастся с 1-го пакета!
  let pre = preloadedChunkCache.get(key);
  if ((!pre || pre.failed || Date.now() - pre.ts >= 4 * 60 * 1000) && start === 0 && reqEnd !== null && reqEnd < 65536) {
    const isAudKey = /_a_|_ya_|_da_|_vra_|_visa_|_tva_|_weba_|_emba_/i.test(key);
    pre = startPrefixWarm(`/api/stream/${encodeURIComponent(key)}`, isAudKey ? 262144 : 1048576);
  }

  // 1) Потоковая отдача из прогретого / летящего префикса (init + sidx + seg1 за 1 соединение!)
  if (pre && !pre.failed && Date.now() - pre.ts < 4 * 60 * 1000) {
    const wasReady = pre.done || (reqEnd !== null && pre.received >= reqEnd + 1);
    if (reqEnd !== null && start >= 0 && reqEnd < pre.targetBytes && reqEnd >= start) {
      await pre.waitForBytes(reqEnd + 1);
      if (!pre.failed && pre.received > start) {
        const actualEnd = Math.min(reqEnd, pre.received - 1);
        const slice = pre.slice(start, actualEnd);
        const total = pre.total || entry.size || 0;
        if (total > 0 && !entry.size) entry.size = total;
        res.setHeader('Content-Type', pre.contentType || 'application/octet-stream');
        res.setHeader('Accept-Ranges', 'bytes');
        res.setHeader('Cache-Control', 'private, max-age=1800');
        res.setHeader('Content-Length', String(slice.length));
        res.status(206);
        res.setHeader('Content-Range', `bytes ${start}-${actualEnd}/${total || '*'}`);
        logStreamPerf(key, wasReady ? 'RAM_HIT' : 'RAM_PROG', start, slice.length, Date.now() - tReq);
        return res.end(slice);
      }
    } else if (start === 0 && reqEnd === null) {
      const want = Math.min(262144, pre.targetBytes);
      await pre.waitForBytes(want);
      if (!pre.failed && pre.received > 0) {
        const actualEnd = pre.received - 1;
        const slice = pre.slice(0, actualEnd);
        const total = pre.total || entry.size || 0;
        if (total > 0 && !entry.size) entry.size = total;
        res.setHeader('Content-Type', pre.contentType || 'application/octet-stream');
        res.setHeader('Accept-Ranges', 'bytes');
        res.setHeader('Cache-Control', 'private, max-age=1800');
        res.setHeader('Content-Length', String(slice.length));
        res.status(206);
        res.setHeader('Content-Range', `bytes 0-${actualEnd}/${total || '*'}`);
        if (!total || slice.length < total) prefetchNextChunk(key, entry, slice.length);
        logStreamPerf(key, wasReady ? 'RAM_HIT' : 'RAM_PROG', 0, slice.length, Date.now() - tReq);
        return res.end(slice);
      }
    }
  }

  // 2) Неблокирующая проверка готового read-ahead чанка (никогда не ждём!)
  if (reqEnd === null) {
    const raKey = `${key}@${start}`;
    const ra = readAheadCache.get(raKey);
    if (ra && ra.buf && ra.buf.length > 0 && Date.now() - ra.ts < 3 * 60 * 1000) {
      readAheadCache.delete(raKey);
      const total = ra.total || entry.size || 0;
      if (total > 0 && !entry.size) entry.size = total;
      res.setHeader('Content-Type', ra.contentType);
      res.setHeader('Accept-Ranges', 'bytes');
      res.setHeader('Cache-Control', 'private, max-age=1800');
      res.setHeader('Content-Length', String(ra.buf.length));
      res.status(206);
      res.setHeader('Content-Range', `bytes ${start}-${start + ra.buf.length - 1}/${total || '*'}`);
      if (!total || start + ra.buf.length < total) prefetchNextChunk(key, entry, start + ra.buf.length);
      logStreamPerf(key, 'RA_HIT', start, ra.buf.length, Date.now() - tReq);
      return res.end(ra.buf);
    }
  }

  const controller = new AbortController();
  res.on('close', () => { if (!res.writableEnded) controller.abort(); });

  try {
    const FIRST_CHUNK = 1024 * 1024;
    const NEXT_CHUNK = 4 * 1024 * 1024;
    const maxEnd = entry.size > 0 ? entry.size - 1 : Infinity;
    let end;
    if (reqEnd !== null) {
      end = Math.min(reqEnd, maxEnd);
    } else {
      const chunk = start === 0 ? FIRST_CHUNK : NEXT_CHUNK;
      end = Math.min(start + chunk - 1, maxEnd);
    }
    end = Math.max(start, end);

    let reqObj = buildGooglevideoRangeRequest(entry, start, end);
    let upstream = await fetch(reqObj.url, { headers: reqObj.headers, signal: controller.signal });

    if ((!upstream.ok && upstream.status !== 206) && reqObj.useQueryRange) {
      const fbHeaders = { ...entry.headers };
      delete fbHeaders['Accept-Encoding'];
      fbHeaders['Range'] = `bytes=${start}-${end}`;
      reqObj = { url: entry.url, headers: fbHeaders, useQueryRange: false };
      upstream = await fetch(reqObj.url, { headers: reqObj.headers, signal: controller.signal });
    }

    if (!upstream.ok && upstream.status !== 206) {
      return res.status(upstream.status).end();
    }

    let total = entry.size || 0;
    const upstreamCR = upstream.headers.get('content-range');
    const upstreamCL = Number(upstream.headers.get('content-length') || 0);
    let actualEnd = end;

    if (upstreamCR) {
      const m = upstreamCR.match(/bytes\s+\d+-(\d+)\/(\d+|\*)/);
      if (m) {
        actualEnd = parseInt(m[1], 10);
        if (m[2] !== '*') {
          total = parseInt(m[2], 10);
          entry.size = total;
        }
      }
    } else if (upstreamCL > 0) {
      actualEnd = start + upstreamCL - 1;
    }

    if (reqEnd === null && (!total || actualEnd + 1 < total)) {
      prefetchNextChunk(key, entry, actualEnd + 1);
    }

    res.setHeader('Accept-Ranges', 'bytes');
    res.setHeader('Cache-Control', 'private, max-age=1800');
    const ct = upstream.headers.get('content-type');
    if (ct) res.setHeader('Content-Type', ct);

    const len = upstreamCL || (actualEnd - start + 1);
    logStreamPerf(key, 'NET', start, len, Date.now() - tReq);

    if (reqObj.useQueryRange && upstream.status === 200) {
      res.status(req.headers.range ? 206 : 200);
      res.setHeader('Content-Length', String(len));
      if (req.headers.range) {
        res.setHeader('Content-Range', `bytes ${start}-${start + len - 1}/${total || '*'}`);
      }
    } else {
      res.status(upstream.status);
      if (upstreamCL) res.setHeader('Content-Length', String(upstreamCL));
      if (upstreamCR) res.setHeader('Content-Range', upstreamCR);
    }

    if (upstream.body) {
      const st = Readable.fromWeb(upstream.body);
      st.on('error', () => {});
      st.pipe(res);
    } else {
      res.end();
    }
  } catch (e) {
    if (e.name !== 'AbortError') res.status(502).end();
  }
});

function extractContinuation(node, allowShelf = false) {
  if (!node || typeof node !== 'object') return null;
  if (Array.isArray(node)) {
    for (const item of node) {
      const t = extractContinuation(item, allowShelf);
      if (t) return t;
    }
    return null;
  }
  // Ищем токен только в основной ленте (sectionListRenderer / continuationItems), игнорируя горизонтальные полки
  if (!allowShelf && (node.horizontalListRenderer || node.shelfRenderer)) return null;
  if (node.continuationItemRenderer?.continuationEndpoint?.continuationCommand?.token) {
    return node.continuationItemRenderer.continuationEndpoint.continuationCommand.token;
  }
  if (node.nextContinuationData?.continuation) {
    return node.nextContinuationData.continuation;
  }
  for (const k of Object.keys(node)) {
    const t = extractContinuation(node[k], allowShelf);
    if (t) return t;
  }
  return null;
}


const fastAudioCache = new Map();
app.get('/api/audio_fast/:id', async (req, res) => {
  try {
    const id = String(req.params.id || '').replace(/[^a-zA-Z0-9_-]/g, '');
    if (id.length !== 11) return res.status(400).json({ error: 'bad id' });
    const hit = fastAudioCache.get(id);
    if (hit && Date.now() - hit.ts < 45 * 60 * 1000) return res.json(hit.val);
    const pickFromClient = async (client, tag) => {
      if (!client) return null;
      const info = await client.getBasicInfo(id);
      if (info?.playability_status?.status && info.playability_status.status !== 'OK') return null;
      const fmts = (info?.streaming_data?.adaptive_formats || []).filter(f => String(f.mime_type || '').startsWith('audio/'));
      if (!fmts.length) return null;
      fmts.sort((a, b) => {
        const am = String(a.mime_type || '').includes('mp4') ? 1 : 0;
        const bm = String(b.mime_type || '').includes('mp4') ? 1 : 0;
        return am !== bm ? bm - am : (Number(b.bitrate || 0) - Number(a.bitrate || 0));
      });
      const sessionPlayer = client.session?.player || ytPublic?.session?.player || null;
      const ua = client.session?.context?.client?.userAgent || DESKTOP_CHROME_UA;
      for (const f of fmts.slice(0, 3)) {
        let u = (tag === 'android_vr' && typeof f.url === 'string' && f.url.startsWith('http')) ? f.url : '';
        if (!u && typeof f.decipher === 'function' && sessionPlayer) { try { u = await f.decipher(sessionPlayer); } catch {} }
        if (!u && typeof f.url === 'string' && f.url.startsWith('http')) u = f.url;
        if (u && u.startsWith('http')) return { url: u, mime: String(f.mime_type || 'audio/mp4').split(';')[0], headers: { 'User-Agent': ua }, source: tag };
      }
      return null;
    };
    const tasks = [];
    if (ytVr) tasks.push(pickFromClient(ytVr, 'android_vr'));
    if (ytAuth && ytAuthReady) tasks.push(pickFromClient(ytAuth, 'web_auth'));
    else if (ytPublic) tasks.push(pickFromClient(ytPublic, 'web_pub'));
    const winner = await new Promise((resolve) => {
      if (!tasks.length) return resolve(null);
      let left = tasks.length, done = false;
      for (const p of tasks) {
        Promise.resolve(p).then((r) => {
          if (!done && r && r.url) { done = true; resolve(r); }
          else if (--left === 0 && !done) resolve(null);
        }).catch(() => { if (--left === 0 && !done) resolve(null); });
      }
    });
    if (!winner) return res.status(404).json({ error: 'no fast audio' });
    if (fastAudioCache.size > 120) fastAudioCache.delete(fastAudioCache.keys().next().value);
    fastAudioCache.set(id, { ts: Date.now(), val: winner });
    res.json(winner);
  } catch (e) { res.status(500).json({ error: e?.message || 'err' }); }
});

let homeFeedMemCache = { ts: 0, data: null };
app.get('/api/home', async (req, res) => {
  try {
    const cont = req.query.continuation;
    if (!cont && req.query.fresh !== '1' && homeFeedMemCache.data && (Date.now() - homeFeedMemCache.ts < 180000)) return res.json(homeFeedMemCache.data);
    const payload = cont ? { continuation: cont } : { browseId: 'FEwhat_to_watch' };
    if (!cont && !ytAuthReady && ytAuthInitPromise) {
      await Promise.race([ytAuthInitPromise.catch(() => {}), new Promise(r => setTimeout(r, 5000))]);
    }
    const primary = (ytAuthReady && ytAuth) ? ytAuth : ytPublic;
    let response = await primary.actions.execute('/browse', payload);
    let videos = uniqueById(extractRawVideos(response.data));
    let continuation = extractContinuation(response.data);

    if (!cont && videos.length === 0) {
      const secondary = (primary === ytAuth) ? ytPublic : (ytAuthReady && ytAuth ? ytAuth : null);
      if (secondary) {
        try {
          const r2 = await secondary.actions.execute('/browse', payload);
          const v2 = uniqueById(extractRawVideos(r2.data));
          if (v2.length > 0) {
            videos = v2;
            continuation = extractContinuation(r2.data);
          }
        } catch {}
      }
    }

    if (!cont && videos.length === 0 && ytPublic) {
      try {
        const r3 = await ytPublic.actions.execute('/browse', { browseId: 'FEtrending' });
        const v3 = uniqueById(extractRawVideos(r3.data));
        if (v3.length > 0) {
          videos = v3;
          continuation = extractContinuation(r3.data);
        }
      } catch {}
    }

    if (!cont && videos.length > 0) homeFeedMemCache = { ts: Date.now(), data: { videos, continuation } };
    res.json({ videos, continuation });
  } catch (e) {
    res.status(500).json({ error: e.message });
  }
});


function extractRawChannels(node, list = []) {
  if (!node || typeof node !== 'object') return list;
  if (Array.isArray(node)) {
    for (const item of node) extractRawChannels(item, list);
    return list;
  }
  if (node.channelRenderer) {
    const ch = node.channelRenderer;
    const id = ch.channelId || ch.navigationEndpoint?.browseEndpoint?.browseId || '';
    const title = getText(ch.title);
    if (id && title) {
      const subText = getText(ch.subscriberCountText);
      const vidText = getText(ch.videoCountText);
      const handle = subText.startsWith('@') ? subText : '';
      const subscribers = subText.startsWith('@') ? vidText : subText;
      const videosCount = subText.startsWith('@') ? '' : vidText;
      list.push({
        id,
        title,
        handle,
        subscribers,
        videosCount,
        avatar: bestAvatar(ch.thumbnail?.thumbnails),
        isSubscribed: subscribedChannelIds.has(id)
      });
    }
    return list;
  }
  for (const k of Object.keys(node)) extractRawChannels(node[k], list);
  return list;
}

app.get('/api/suggest', async (req, res) => {
  const q = String(req.query.q || '').trim();
  if (!q) return res.json({ suggestions: [] });
  try {
    const ac = new AbortController();
    const t = setTimeout(() => ac.abort(), 3000);
    const url = 'https://suggestqueries.google.com/complete/search?client=firefox&ds=yt&q=' + encodeURIComponent(q);
    const r = await fetch(url, {
      headers: { 'User-Agent': 'Mozilla/5.0 (Linux; Android 13; Mobile) AppleWebKit/537.36' },
      signal: ac.signal
    });
    clearTimeout(t);
    if (!r.ok) return res.json({ suggestions: [] });
    const data = await r.json();
    const list = Array.isArray(data?.[1]) ? data[1].slice(0, 10).map(String) : [];
    res.json({ suggestions: list });
  } catch {
    res.json({ suggestions: [] });
  }
});

app.get('/api/search', async (req, res) => {
  try {
    const q = req.query.q;
    const cont = req.query.continuation;
    if (!q && !cont) return res.json({ channels: [], videos: [], continuation: null });
    const payload = cont ? { continuation: cont } : { query: q };
    const response = await ytPublic.actions.execute('/search', payload);
    const channels = cont ? [] : uniqueById(extractRawChannels(response.data)).slice(0, 3);
    res.json({
      channels,
      videos: uniqueById(extractRawVideos(response.data)),
      continuation: extractContinuation(response.data)
    });
  } catch (e) {
    res.status(500).json({ error: e.message });
  }
});


function findRetubeCookiesFile() {
  const candidates = [
    process.env.RETUBE_COOKIES_FILE,
    path.join(process.env.LOCALAPPDATA || os.homedir(), 'ReTubeMusical2007', 'cookies.txt'),
    path.join(os.homedir(), 'ReTubeMusical2007', 'cookies.txt'),
    path.resolve('../user_data/cookies.txt'),
    path.resolve('../cookies.txt'),
  ].filter(Boolean);
  for (const p of candidates) {
    try {
      if (fs.existsSync(p) && fs.statSync(p).size > 20) return p;
    } catch {}
  }
  return null;
}

const inFlightYtDlp = new Map();
const basicInfoCache = new Map();
const readyVideoCache = new Map();

function getBasicInfoCached(id) {
  const hit = basicInfoCache.get(id);
  if (hit && Date.now() - hit.ts < 5 * 60 * 1000) return hit.promise;
  if (videoInfoCache.has(id)) return videoInfoCache.get(id).promise;
  const promise = ytPublic.getBasicInfo(id).catch(err => {
    basicInfoCache.delete(id);
    throw err;
  });
  if (basicInfoCache.size > 60) basicInfoCache.delete(basicInfoCache.keys().next().value);
  basicInfoCache.set(id, { ts: Date.now(), promise });
  return promise;
}

async function getStreamsViaYtDlp(id, isBg = false) {
  const cached = videoDataCache.get(id);
  if (cached && Date.now() - cached.ts < 5 * 60 * 1000) return cached.val;
  if (inFlightYtDlp.has(id)) return inFlightYtDlp.get(id);

  const task = (async () => {
    let data = null;
    try {
      const ac = new AbortController();
      const t = setTimeout(() => ac.abort(), 28000);
      const qBg = isBg ? '?bg=1' : '';
      const r = await nativeFetch(`http://127.0.0.1:5000/api/ytdlp_info/${encodeURIComponent(id)}${qBg}`, { signal: ac.signal });
      clearTimeout(t);
      if (r.ok) {
        const parsed = await r.json();
        if (parsed && Array.isArray(parsed.formats) && parsed.formats.length) data = parsed;
        else console.log(`[PERF] ytdlp_http ${id} 200 but 0 formats`);
      } else {
        console.log(`[PERF] ytdlp_http ${id} HTTP ${r.status}`);
      }
    } catch (e) {
      console.log(`[PERF] ytdlp_http ${id} err=${e?.message || e}`);
    }

    if (!data && !isBg) {
      const videoUrl = `https://www.youtube.com/watch?v=${id}`;
      const cookiesFile = findRetubeCookiesFile();
      const attempts = cookiesFile
        ? [
            ['-J', '--no-warnings', '--no-playlist', videoUrl],
            ['-J', '--no-warnings', '--no-playlist', '--cookies', cookiesFile, videoUrl]
          ]
        : [
            ['-J', '--no-warnings', '--no-playlist', videoUrl]
          ];
      let stdout = '';
      let lastErr = null;
      for (const args of attempts) {
        try {
          const res = await execFileAsync('yt-dlp', args, { maxBuffer: 25 * 1024 * 1024 });
          stdout = res.stdout;
          lastErr = null;
          break;
        } catch (e) {
          lastErr = e;
        }
      }
      if (lastErr) throw lastErr;
      data = JSON.parse(stdout);
    }

    if (!data) throw new Error('yt-dlp returned no formats');

    const formats = data.formats || [];
    const baseHeaders = data.http_headers || {};
    const qMap = new Map();

    const rawAudios = formats
      .filter(f => f.vcodec === 'none' && f.acodec && f.acodec !== 'none' && f.url && f.protocol !== 'm3u8_native')
      .sort((a, b) => {
        const m4aA = a.ext === 'm4a' ? 1 : 0;
        const m4aB = b.ext === 'm4a' ? 1 : 0;
        if (m4aB !== m4aA) return m4aB - m4aA;
        return (b.abr || b.tbr || 0) - (a.abr || a.tbr || 0);
      });

    const audioMap = new Map();
    for (const a of rawAudios) {
      const langKey = (a.language || 'default') + '|' + (a.format_note?.toLowerCase().includes('original') ? 'orig' : '');
      if (audioMap.has(langKey)) continue;
      let label = a.format_note || a.language || 'Original';
      label = label.replace(/,?\s*(low|medium|high|DRC)/gi, '').trim() || (a.language ? a.language.toUpperCase() : 'Original');
      audioMap.set(langKey, {
        label,
        lang: a.language || '',
        isDefault: a.language_preference > 0 || /default|original/i.test(a.format_note || ''),
        url: cacheStream(`${id}_a_${a.format_id}`, a.url, a.http_headers || baseHeaders, a.filesize || 0)
      });
    }

    const audioTracks = [...audioMap.values()].sort((a, b) => (b.isDefault ? 1 : 0) - (a.isDefault ? 1 : 0));
    const audioUrl = audioTracks[0]?.url || null;

    for (const f of formats) {
      if (f.vcodec !== 'none' && f.acodec !== 'none' && f.url && f.protocol !== 'm3u8_native') {
        const label = f.height ? `${f.height}p` : (f.format_note || '360p');
        qMap.set(label, {
          label,
          height: f.height || 360,
          url: cacheStream(`${id}_c_${f.format_id}`, f.url, f.http_headers || baseHeaders, f.filesize || 0),
          adaptive: false
        });
      }
    }

    if (audioUrl) {
      const videos = formats
        .filter(f => f.vcodec && f.vcodec !== 'none' && f.acodec === 'none' && f.height && f.url && f.protocol !== 'm3u8_native')
        .sort((a, b) => {
          const score = (f) => f.vcodec?.startsWith('avc1') ? 3 : (/^vp0?9/i.test(f.vcodec || '') ? 2 : (f.vcodec?.startsWith('av01') ? 0 : 1));
          const scDiff = score(b) - score(a);
          if (scDiff !== 0) return scDiff;
          return (b.tbr || 0) - (a.tbr || 0);
        });

      for (const f of videos) {
        const fps = f.fps && f.fps > 30 ? Math.round(f.fps) : '';
        const label = `${f.height}p${fps}`;
        if (qMap.has(label)) continue;
        qMap.set(label, {
          label,
          height: f.height,
          url: cacheStream(`${id}_v_${f.format_id}`, f.url, f.http_headers || baseHeaders, f.filesize || 0),
          adaptive: true
        });
      }
    }

    const qualities = [...qMap.values()].sort((a, b) => b.height - a.height);
    const result = { qualities, audioUrl, audioTracks, data };
    if (videoDataCache.size > 40) videoDataCache.delete(videoDataCache.keys().next().value);
    videoDataCache.set(id, { ts: Date.now(), val: result });
    return result;
  })();

  inFlightYtDlp.set(id, task);
  try {
    return await task;
  } finally {
    inFlightYtDlp.delete(id);
  }
}


const dashManifestCache = new Map();
const videoInfoCache = new Map();

function getVideoInfoCached(id) {
  const hit = videoInfoCache.get(id);
  if (hit && Date.now() - hit.ts < 5 * 60 * 1000) return hit.promise;
  const promise = ytPublic.getInfo(id).catch(err => {
    videoInfoCache.delete(id);
    throw err;
  });
  if (videoInfoCache.size > 50) videoInfoCache.delete(videoInfoCache.keys().next().value);
  videoInfoCache.set(id, { ts: Date.now(), promise });
  return promise;
}

const captionCache = new Map();
function registerCaptions(videoId, full) {
  const tracks = full?.captions?.caption_tracks || [];
  if (!Array.isArray(tracks) || !tracks.length) return [];
  const out = [];
  const seen = new Set();
  for (let i = 0; i < tracks.length; i++) {
    const t = tracks[i];
    const baseUrl = t?.base_url || t?.baseUrl;
    if (!baseUrl) continue;
    const lang = String(t.language_code || t.languageCode || 'und');
    const isAuto = t.kind === 'asr';
    const uniqKey = `${lang}|${isAuto ? 'asr' : 'man'}`;
    if (seen.has(uniqKey)) continue;
    seen.add(uniqKey);
    const label = getText(t.name) || lang.toUpperCase();
    const key = `${videoId}_${i}_${lang}`;
    if (captionCache.size > 300) captionCache.delete(captionCache.keys().next().value);
    captionCache.set(key, { baseUrl, videoId, lang, isAuto });
    out.push({ key, lang, label, isAuto });
  }
  return out;
}

function extractDetailsFromInfo(full, fallback = {}) {
  const owner = full?.secondary_info?.owner?.author;
  const details = {
    title: full?.basic_info?.title || fallback.title || '',
    author: owner?.name || fallback.author || '',
    channelId: owner?.id || full?.basic_info?.channel_id || fallback.channelId || '',
    avatar: fixUrl(owner?.best_thumbnail?.url || bestAvatar(owner?.thumbnails) || fallback.avatar || ''),
    subscribers: full?.secondary_info?.owner?.subscriber_count?.text || fallback.subscribers || '',
    views: full?.primary_info?.view_count?.short_view_count?.text || fallback.views || '',
    published: full?.primary_info?.relative_date?.text || full?.primary_info?.published?.text || fallback.published || '',
    likes: formatCount(full?.basic_info?.like_count) || fallback.likes || '',
    description: full?.secondary_info?.description?.text || fallback.description || '',
    related: [],
    captions: registerCaptions(full?.basic_info?.id || fallback.id || 'vid', full)
  };

  const feed = full?.watch_next_feed || [];
  const rel = [];
  for (const item of feed) {
    const vid = item.id || item.content_id;
    const vtitle = getText(item.title) || getText(item.metadata?.title);
    if (!vid || vid.length !== 11 || !vtitle) continue;
    const vauthor = item.author?.name || item.metadata?.metadata?.metadata_rows?.[0]?.metadata_parts?.[0]?.text?.text || '';
    const vviews = getText(item.short_view_count) || item.metadata?.metadata?.metadata_rows?.[1]?.metadata_parts?.[0]?.text?.text || '';
    const vpub = getText(item.published) || item.metadata?.metadata?.metadata_rows?.[1]?.metadata_parts?.[1]?.text?.text || '';
    const vdur = getText(item.duration) || item.content_image?.overlays?.[0]?.badges?.[0]?.text || '';
    const vthumb = bestThumb(item.thumbnails || item.content_image?.image, vid);
    rel.push({ id: vid, title: vtitle, author: vauthor, views: vviews, published: vpub, duration: vdur, thumb: vthumb });
  }
  details.related = uniqueById(rel).slice(0, 20);
  return details;
}

function xmlEsc(str) {
  return String(str || '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&apos;' }[c]));
}

function normLang(code) {
  return String(code || '').trim().toLowerCase().replace(/_/g, '-');
}

function buildDashFromEntries(id, durSec, videoEntries, audioEntries) {
  if (!durSec || !videoEntries.length || !audioEntries.length) return null;

  // Группируем видео по MIME (video/mp4 для H.264/AV1 и video/webm для VP9) — Shaka поддерживает оба сразу!
  const vByMime = new Map();
  const dashHeightsSet = new Set();
  for (const v of videoEntries) {
    if (!v.baseMime || !v.codecs || !v.initEnd || !v.idxEnd) continue;
    if (!vByMime.has(v.baseMime)) vByMime.set(v.baseMime, []);
    vByMime.get(v.baseMime).push(v);
    if (v.height > 0) dashHeightsSet.add(v.height);
  }
  if (!vByMime.size) return null;

  const vSets = [];
  let vSetIdx = 0;
  for (const [mime, list] of vByMime.entries()) {
    const reps = list.map(v => `      <Representation id="v_${xmlEsc(v.itag)}" codecs="${xmlEsc(v.codecs)}" width="${v.width || Math.round(v.height * 16 / 9)}" height="${v.height}" frameRate="${Math.round(v.fps || 30)}" bandwidth="${Math.max(100000, Math.round(v.bandwidth || 500000))}">
        <BaseURL>${xmlEsc(v.proxyUrl)}</BaseURL>
        <SegmentBase indexRange="${v.idxStart}-${v.idxEnd}">
          <Initialization range="${v.initStart}-${v.initEnd}"/>
        </SegmentBase>
      </Representation>`).join('\n');
    vSets.push(`    <AdaptationSet id="v_${vSetIdx++}" mimeType="${xmlEsc(mime)}" contentType="video" segmentAlignment="true" subsegmentAlignment="true">\n${reps}\n    </AdaptationSet>`);
  }

  const dashAudioMeta = [];
  const aSets = audioEntries.map((a, idx) => {
    const setId = `a_${idx}`;
    const roleVal = a.isDefault ? 'main' : 'dub';
    dashAudioMeta.push({ id: setId, lang: a.lang || 'und', label: a.label || 'Original', role: roleVal, isDefault: Boolean(a.isDefault) });
    return `    <AdaptationSet id="${setId}" mimeType="${xmlEsc(a.baseMime)}" contentType="audio" lang="${xmlEsc(a.lang || 'und')}" label="${xmlEsc(a.label || 'Original')}" segmentAlignment="true" subsegmentAlignment="true">
      <Role schemeIdUri="urn:mpeg:dash:role:2011" value="${roleVal}"/>
      <Label>${xmlEsc(a.label || 'Original')}</Label>
      <Representation id="ar_${xmlEsc(a.repId || a.itag || idx)}" codecs="${xmlEsc(a.codecs)}" bandwidth="${Math.max(32000, Math.round(a.bandwidth || 128000))}">
        <BaseURL>${xmlEsc(a.proxyUrl)}</BaseURL>
        <SegmentBase indexRange="${a.idxStart}-${a.idxEnd}">
          <Initialization range="${a.initStart}-${a.initEnd}"/>
        </SegmentBase>
      </Representation>
    </AdaptationSet>`;
  });

  const mpd = `<?xml version="1.0" encoding="UTF-8"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" mediaPresentationDuration="PT${durSec}S" minBufferTime="PT1.5S" profiles="urn:mpeg:dash:profile:isoff-on-demand:2011">
  <Period duration="PT${durSec}S">
${vSets.join('\n')}
${aSets.join('\n')}
  </Period>
</MPD>`;

  if (dashManifestCache.size > 50) dashManifestCache.delete(dashManifestCache.keys().next().value);
  dashManifestCache.set(id, { ts: Date.now(), mpd });
  const dashHeights = [...dashHeightsSet].sort((a, b) => b - a);
  return { dashUrl: `/api/dash/${encodeURIComponent(id)}.mpd`, dashAudioMeta, dashHeights };
}

function buildDashManifest(id, ytdlpData, ytInfo, baseHeaders) {
  const afs = ytInfo?.streaming_data?.adaptive_formats;
  const yFormats = ytdlpData?.formats;
  if (!Array.isArray(afs) || !Array.isArray(yFormats)) return null;

  const yVideoByItag = new Map();
  const yAudioByItag = new Map();
  for (const f of yFormats) {
    if (!f.url || f.protocol === 'm3u8_native') continue;
    const baseItag = String(f.format_id || '').split('-')[0];
    if (!baseItag) continue;
    if (f.vcodec === 'none' && f.acodec && f.acodec !== 'none') {
      if (!yAudioByItag.has(baseItag)) yAudioByItag.set(baseItag, []);
      yAudioByItag.get(baseItag).push(f);
    } else if (f.vcodec && f.vcodec !== 'none' && f.acodec === 'none') {
      if (!yVideoByItag.has(baseItag)) yVideoByItag.set(baseItag, f);
    }
  }

  let durSec = Number(ytdlpData.duration || ytInfo?.basic_info?.duration || 0);
  const vBestByLabel = new Map();
  const aBestByKey = new Map();

  for (const af of afs) {
    const itag = String(af.itag || '');
    const initR = af.init_range || af.initRange;
    const idxR = af.index_range || af.indexRange;
    if (!initR || !idxR) continue;
    const mimeRaw = String(af.mime_type || '');
    const baseMime = mimeRaw.split(';')[0].trim();
    const cm = mimeRaw.match(/codecs="([^"]+)"/);
    const codecs = cm ? cm[1] : '';
    if (!codecs) continue;
    if (!durSec && af.approx_duration_ms) durSec = Math.round(Number(af.approx_duration_ms) / 1000);

    if ((baseMime === 'video/mp4' || baseMime === 'video/webm') && Number(af.height || 0) >= 144) {
      const yf = yVideoByItag.get(itag);
      if (!yf) continue;
      const h = Number(af.height || yf.height || 0);
      const fps = Number(af.fps || yf.fps || 30);
      const label = fps > 35 ? `${h}p${Math.round(fps)}` : `${h}p`;
      const isAvc = codecs.startsWith('avc1');
      const isVp9 = /^vp0?9/i.test(codecs);
      const isAv1 = codecs.startsWith('av01');
      const bonus = (isAvc && h <= 1080) ? 30000000 : (isVp9 ? 20000000 : (isAv1 ? 5000000 : 10000000));
      const score = bonus + Number(af.bitrate || 0);
      if (!vBestByLabel.has(label) || score > vBestByLabel.get(label).score) {
        const key = `${id}_v_${yf.format_id}`;
        const proxyUrl = cacheStream(key, yf.url, yf.http_headers || baseHeaders, yf.filesize || af.content_length || 0);
        vBestByLabel.set(label, {
          itag, baseMime, codecs, proxyUrl, score,
          bandwidth: Number(af.bitrate || (yf.tbr ? yf.tbr * 1000 : 500000)),
          width: Number(af.width || yf.width || 0),
          height: h, fps,
          initStart: initR.start, initEnd: initR.end,
          idxStart: idxR.start, idxEnd: idxR.end
        });
      }
    } else if (baseMime === 'audio/mp4' || baseMime === 'audio/webm') {
      const candidates = yAudioByItag.get(itag) || [];
      if (!candidates.length) continue;
      const afTrackName = af.audio_track?.display_name || '';
      const afLangFull = normLang((af.audio_track?.id || '').split('.')[0] || af.language || '');
      const afLangBase = afLangFull.split('-')[0];
      const afIsOrig = Boolean(af.audio_track?.audio_is_default || /original|default/i.test(afTrackName));

      let yf = null;
      if (candidates.length === 1) yf = candidates[0];
      else if (afLangFull) {
        const isYfOrig = (c) => (Number(c.language_preference) || 0) > 0 || /original|default/i.test(c.format_note || '');
        yf = candidates.find(c => normLang(c.language) === afLangFull && isYfOrig(c) === afIsOrig)
          || candidates.find(c => normLang(c.language).split('-')[0] === afLangBase && isYfOrig(c) === afIsOrig)
          || candidates.find(c => normLang(c.language) === afLangFull)
          || candidates.find(c => normLang(c.language).split('-')[0] === afLangBase);
      } else {
        yf = candidates.find(c => (Number(c.language_preference) || 0) > 0 || /original|default/i.test(c.format_note || '')) || candidates[0];
      }
      if (!yf) continue;

      const lang = normLang(afLangFull || yf.language || 'und') || 'und';
      const isDefault = afIsOrig || (Number(yf.language_preference) || 0) > 0 || /original|default/i.test(yf.format_note || '');
      let label = afTrackName || yf.format_note || (lang !== 'und' ? lang.toUpperCase() : 'Original');
      label = label.replace(/,?\s*(low|medium|high|DRC)/gi, '').trim() || (lang !== 'und' ? lang.toUpperCase() : 'Original');
      const trackKey = `${lang}|${isDefault ? 'orig' : 'dub'}`;
      const score = (baseMime === 'audio/mp4' ? 1000000 : 0) + Number(af.bitrate || 0);
      if (!aBestByKey.has(trackKey) || score > aBestByKey.get(trackKey).score) {
        const key = `${id}_a_${yf.format_id}`;
        const proxyUrl = cacheStream(key, yf.url, yf.http_headers || baseHeaders, yf.filesize || af.content_length || 0);
        aBestByKey.set(trackKey, {
          itag, repId: String(yf.format_id), baseMime, codecs, proxyUrl, lang, label, isDefault, score,
          bandwidth: Number(af.bitrate || (yf.abr ? yf.abr * 1000 : 128000)),
          initStart: initR.start, initEnd: initR.end,
          idxStart: idxR.start, idxEnd: idxR.end
        });
      }
    }
  }

  const vList = [...vBestByLabel.values()].sort((a, b) => b.height - a.height || b.fps - a.fps);
  const aList = [...aBestByKey.values()].sort((a, b) => (b.isDefault ? 1 : 0) - (a.isDefault ? 1 : 0));
  return buildDashFromEntries(id, durSec, vList, aList);
}

app.get('/api/dash/:id.mpd', (req, res) => {
  const hit = dashManifestCache.get(req.params.id);
  if (!hit) return res.status(404).end();
  res.setHeader('Content-Type', 'application/dash+xml');
  res.setHeader('Cache-Control', 'no-cache');
  res.send(hit.mpd);
});


// ============================================================
// СИНХРОНИЗАЦИЯ С YOUTUBE (ЛАЙКИ, ПОДПИСКИ, СМОТРЕТЬ ПОЗЖЕ, ИСТОРИЯ)
// ============================================================
const likedIds = new Set();
const watchLaterIds = new Set();
const subscribedChannelIds = new Set();
const authVideoInfoCache = new Map();
let lastAccountSyncTs = 0;

function extractChannelIds(node, set) {
  if (!node || typeof node !== 'object') return;
  if (Array.isArray(node)) {
    for (const it of node) extractChannelIds(it, set);
    return;
  }
  const cid = node.channelRenderer?.channelId
    || node.gridChannelRenderer?.channelId
    || (node.tileRenderer?.contentType === 'TILE_CONTENT_TYPE_CHANNEL' ? node.tileRenderer.contentId : '')
    || node.browseEndpoint?.browseId;
  if (typeof cid === 'string' && /^UC[\w-]{20,}$/.test(cid)) {
    set.add(cid);
  }
  for (const k of Object.keys(node)) extractChannelIds(node[k], set);
}

async function syncAccountSets(force = false) {
  if (!ytAuthReady || !ytAuth) return;
  if (!force && Date.now() - lastAccountSyncTs < 10 * 60 * 1000) return;
  lastAccountSyncTs = Date.now();
  try {
    const [llRes, wlRes, chRes] = await Promise.allSettled([
      ytAuth.actions.execute('/browse', { browseId: 'VLLL' }),
      ytAuth.actions.execute('/browse', { browseId: 'VLWL' }),
      ytAuth.actions.execute('/browse', { browseId: 'FEchannels' })
    ]);
    if (llRes.status === 'fulfilled' && llRes.value?.data) {
      likedIds.clear();
      for (const v of extractRawVideos(llRes.value.data)) likedIds.add(v.id);
    }
    if (wlRes.status === 'fulfilled' && wlRes.value?.data) {
      watchLaterIds.clear();
      for (const v of extractRawVideos(wlRes.value.data)) watchLaterIds.add(v.id);
    }
    if (chRes.status === 'fulfilled' && chRes.value?.data) {
      subscribedChannelIds.clear();
      extractChannelIds(chRes.value.data, subscribedChannelIds);
    }
  } catch {}
}

function getAuthVideoInfoCached(id) {
  if (!ytAuthReady || !ytAuth) return Promise.reject(new Error('not auth'));
  const hit = authVideoInfoCache.get(id);
  if (hit && Date.now() - hit.ts < 5 * 60 * 1000) return hit.promise;
  const promise = ytAuth.getInfo(id).catch(err => {
    authVideoInfoCache.delete(id);
    throw err;
  });
  if (authVideoInfoCache.size > 40) authVideoInfoCache.delete(authVideoInfoCache.keys().next().value);
  authVideoInfoCache.set(id, { ts: Date.now(), promise });
  return promise;
}

function inspectAuthState(node, state, depth = 0) {
  if (!node || typeof node !== 'object' || depth > 14) return;
  if (Array.isArray(node)) {
    for (const it of node) inspectAuthState(it, state, depth + 1);
    return;
  }
  if (state.likeStatus === null) {
    if (typeof node.likeStatus === 'string' && ['LIKE', 'DISLIKE', 'INDIFFERENT'].includes(node.likeStatus)) {
      state.likeStatus = node.likeStatus;
    } else if (typeof node.is_liked === 'boolean' && node.is_liked) {
      state.likeStatus = 'LIKE';
    } else if (typeof node.is_disliked === 'boolean' && node.is_disliked) {
      state.likeStatus = 'DISLIKE';
    } else if (node.toggleButtonRenderer?.isToggled === true) {
      const ico = node.toggleButtonRenderer?.defaultIcon?.iconType;
      if (ico === 'LIKE') state.likeStatus = 'LIKE';
      else if (ico === 'DISLIKE') state.likeStatus = 'DISLIKE';
    }
  }
  if (state.isSubscribed === null) {
    if (typeof node.subscribed === 'boolean') state.isSubscribed = node.subscribed;
    else if (typeof node.isSubscribed === 'boolean') state.isSubscribed = node.isSubscribed;
    else if (typeof node.is_subscribed === 'boolean') state.isSubscribed = node.is_subscribed;
  }
  for (const k of Object.keys(node)) {
    if (k === 'streaming_data' || k === 'watch_next_feed' || k === 'formats' || k === 'adaptive_formats') continue;
    inspectAuthState(node[k], state, depth + 1);
  }
}

async function resolveVideoUserState(videoId, channelId, authInfoObj = null) {
  const state = { likeStatus: null, isSubscribed: null };
  if (authInfoObj) {
    inspectAuthState(authInfoObj.primary_info, state);
    inspectAuthState(authInfoObj.secondary_info, state);
    inspectAuthState(authInfoObj.page?.[1], state);
  }
  if (state.likeStatus === null) {
    state.likeStatus = likedIds.has(videoId) ? 'LIKE' : 'INDIFFERENT';
  }
  if (state.isSubscribed === null) {
    state.isSubscribed = channelId ? subscribedChannelIds.has(channelId) : false;
  }
  return {
    likeStatus: state.likeStatus,
    isSubscribed: Boolean(state.isSubscribed),
    isWatchLater: watchLaterIds.has(videoId)
  };
}

app.get('/api/sync/state', async (req, res) => {
  await syncAccountSets(req.query.force === '1');
  res.json({
    liked: [...likedIds],
    watchLater: [...watchLaterIds],
    subscribed: [...subscribedChannelIds],
    offlineVideos: loadOfflineVideosMeta().filter(v => findOfflineVideoFile(v.id)).map(v => v.id)
  });
});

app.post('/api/like', async (req, res) => {
  const { videoId, action } = req.body || {};
  if (!videoId) return res.status(400).json({ error: 'videoId required' });
  const rating = action === 'like' ? 'LIKE' : (action === 'dislike' ? 'DISLIKE' : 'INDIFFERENT');
  let synced = false;
  let lastErr = null;

  try {
    if (action === 'like') {
      if (ytAuth.interact?.like) await ytAuth.interact.like(videoId);
      else await ytAuth.actions.execute('/like/like', { target: { videoId } });
    } else if (action === 'dislike') {
      if (ytAuth.interact?.dislike) await ytAuth.interact.dislike(videoId);
      else await ytAuth.actions.execute('/like/dislike', { target: { videoId } });
    } else {
      if (ytAuth.interact?.removeRating) await ytAuth.interact.removeRating(videoId);
      else await ytAuth.actions.execute('/like/removelike', { target: { videoId } });
    }
    synced = true;
  } catch (e) {
    lastErr = e;
  }

  if (!synced) {
    try {
      const r = await fetch('http://127.0.0.1:5000/api/yt_rate', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ videoId, rating })
      });
      const j = await r.json();
      if (r.ok && j.ok) synced = true;
      else lastErr = new Error(j.error || 'ReTube rate failed');
    } catch (e2) {
      lastErr = e2;
    }
  }

  if (!synced) {
    return res.status(500).json({ error: lastErr?.message || 'Rating update failed' });
  }
  if (rating === 'LIKE') likedIds.add(videoId);
  else likedIds.delete(videoId);
  authVideoInfoCache.delete(videoId);
  res.json({ ok: true, likeStatus: rating });
});

app.post('/api/subscribe', async (req, res) => {
  const { channelId, subscribe } = req.body || {};
  if (!channelId) return res.status(400).json({ error: 'channelId required' });
  try {
    if (subscribe) {
      if (ytAuth.interact?.subscribe) await ytAuth.interact.subscribe(channelId);
      else await ytAuth.actions.execute('/subscription/subscribe', { channelIds: [channelId] });
      subscribedChannelIds.add(channelId);
    } else {
      if (ytAuth.interact?.unsubscribe) await ytAuth.interact.unsubscribe(channelId);
      else await ytAuth.actions.execute('/subscription/unsubscribe', { channelIds: [channelId] });
      subscribedChannelIds.delete(channelId);
    }
    res.json({ ok: true, isSubscribed: Boolean(subscribe) });
  } catch (e) {
    res.status(500).json({ error: e.message });
  }
});

app.post('/api/watchlater', async (req, res) => {
  const { videoId, save } = req.body || {};
  if (!videoId) return res.status(400).json({ error: 'videoId required' });
  try {
    const actions = save
      ? [{ action: 'ACTION_ADD_VIDEO', addedVideoId: videoId }]
      : [{ action: 'ACTION_REMOVE_VIDEO_BY_VIDEO_ID', removedVideoId: videoId }];
    await ytAuth.actions.execute('/browse/edit_playlist', { playlistId: 'WL', actions });
    if (save) watchLaterIds.add(videoId);
    else watchLaterIds.delete(videoId);
    res.json({ ok: true, isWatchLater: Boolean(save) });
  } catch (e) {
    res.status(500).json({ error: e.message });
  }
});

app.post('/api/history/report', async (req, res) => {
  const { videoId, currentTime = 0, duration = 0, initial = false } = req.body || {};
  if (!videoId) return res.status(400).json({ error: 'videoId required' });
  try {
    const authInfo = await getAuthVideoInfoCached(videoId);
    if (initial && typeof authInfo.addToWatchHistory === 'function') {
      await authInfo.addToWatchHistory();
    }
    const wtBase = authInfo?.playback_tracking?.videostats_watchtime_url?.base_url
      || authInfo?.page?.[0]?.playbackTracking?.videostatsWatchtimeUrl?.baseUrl;
    if (wtBase && Number(currentTime) >= 3) {
      const sec = Math.floor(Number(currentTime));
      const cpn = authInfo.cpn || Math.random().toString(36).slice(2, 18);
      const u = new URL(wtBase);
      u.searchParams.set('ver', '2');
      u.searchParams.set('cpn', cpn);
      u.searchParams.set('cmt', String(sec));
      u.searchParams.set('st', String(Math.max(0, sec - 20)));
      u.searchParams.set('et', String(sec));
      if (duration > 0) u.searchParams.set('len', String(Math.floor(duration)));
      u.searchParams.set('state', 'playing');
      u.searchParams.set('final', '1');
      await ytAuth.session.http.fetch(u.toString(), { client: 'TV' }).catch(() => {});
    }
    res.json({ ok: true });
  } catch (e) {
    res.status(500).json({ error: e.message });
  }
});



function extractPersonalizedRelated(authInfo, excludeId) {
  if (!authInfo) return [];
  const raw = [];
  const feed = authInfo.watch_next_feed || [];
  for (const item of feed) {
    const vid = item.id || item.content_id;
    const vtitle = getText(item.title) || getText(item.metadata?.title);
    if (!vid || vid.length !== 11 || vid === excludeId || !vtitle) continue;
    const vauthor = item.author?.name || item.metadata?.metadata?.metadata_rows?.[0]?.metadata_parts?.[0]?.text?.text || '';
    const vviews = getText(item.short_view_count) || item.metadata?.metadata?.metadata_rows?.[1]?.metadata_parts?.[0]?.text?.text || '';
    const vpub = getText(item.published) || item.metadata?.metadata?.metadata_rows?.[1]?.metadata_parts?.[1]?.text?.text || '';
    const vdur = getText(item.duration) || item.content_image?.overlays?.[0]?.badges?.[0]?.text || '';
    const vthumb = bestThumb(item.thumbnails || item.content_image?.image, vid);
    raw.push({ id: vid, title: vtitle, author: vauthor, views: vviews, published: vpub, duration: vdur, thumb: vthumb });
  }
  if (raw.length < 4 && authInfo.page?.[1]) {
    for (const v of extractRawVideos(authInfo.page[1])) {
      if (v.id && v.id !== excludeId) raw.push(v);
    }
  }
  return uniqueById(raw).slice(0, 20);
}

app.get('/api/video/:id/meta', async (req, res) => {
  const id = req.params.id;
  try {
    const [pubRes, authRes] = await Promise.allSettled([
      getVideoInfoCached(id),
      getAuthVideoInfoCached(id)
    ]);
    if (pubRes.status !== 'fulfilled') throw pubRes.reason;
    const details = extractDetailsFromInfo(pubRes.value);
    const authObj = authRes.status === 'fulfilled' ? authRes.value : null;
    const personalRel = extractPersonalizedRelated(authObj, id);
    if (personalRel.length >= 3) {
      details.related = personalRel;
    }
    const userState = await resolveVideoUserState(id, details.channelId, authObj);
    res.json({ ...details, ...userState, isOffline: Boolean(findOfflineVideoFile(id)) });
  } catch (e) {
    res.status(500).json({ error: e.message });
  }
});


const ytiStreamCache = new Map();
const fastClientFails = { android_vr: { n: 0, until: 0 }, web_pub: { n: 0, until: 0 }, web_auth: { n: 0, until: 0 }, web_emb: { n: 0, until: 0 } };
const DESKTOP_CHROME_UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36';

function canUseFastClient(tag) {
  const st = fastClientFails[tag];
  if (!st) return true;
  if (st.until && Date.now() < st.until) return false;
  if (st.until && Date.now() >= st.until) { st.n = 0; st.until = 0; }
  return true;
}

function markFastClientResult(tag, ok) {
  const st = fastClientFails[tag];
  if (!st) return;
  if (ok) {
    st.n = 0;
    st.until = 0;
  } else {
    st.n++;
    if (st.n >= 2) st.until = Date.now() + 5 * 60 * 1000;
  }
}

async function resolveInnertubeClientStreams(id, client, tag, prefQuality = 720, isPreload = false) {
  if (!client || !canUseFastClient(tag)) return null;
  const t0 = Date.now();
  try {
    const infoObj = tag === 'web_pub' ? await getBasicInfoCached(id) : await client.getBasicInfo(id);
    const apiMs = Date.now() - t0;
    const pStatus = infoObj?.playability_status?.status;
    const adaptive = infoObj?.streaming_data?.adaptive_formats;
    if ((pStatus && pStatus !== 'OK') || !Array.isArray(adaptive) || !adaptive.length) {
      const reason = infoObj?.playability_status?.reason || '';
      console.log(`[PERF] ${tag} ${id} status=${pStatus || 'NONE'} reason=${reason} in ${apiMs}ms`);
      markFastClientResult(tag, false);
      return null;
    }

    const sessionPlayer = client.session?.player || ytPublic?.session?.player || null;
    const ua = client.session?.context?.client?.userAgent || DESKTOP_CHROME_UA;
    const baseHeaders = { 'User-Agent': ua };

    const decipherOne = async (f) => {
      if (tag === 'android_vr' && typeof f.url === 'string' && f.url.startsWith('http')) return f.url;
      try {
        if (typeof f.decipher === 'function' && sessionPlayer) {
          const u = await f.decipher(sessionPlayer);
          if (typeof u === 'string' && u.startsWith('http')) return u;
        }
      } catch {}
      return (typeof f.url === 'string' && f.url.startsWith('http')) ? f.url : null;
    };

    // 1) Аудиодорожки
    const audioCandidates = adaptive.filter(f => f.has_audio && !f.has_video);
    const aMap = new Map();
    for (const a of audioCandidates) {
      const mimeRaw = String(a.mime_type || '');
      const baseMime = mimeRaw.split(';')[0].trim();
      const cm = mimeRaw.match(/codecs="([^"]+)"/);
      const codecs = cm ? cm[1] : '';
      const lang = normLang((a.audio_track?.id || '').split('.')[0] || a.language || 'und') || 'und';
      const disp = a.audio_track?.display_name || '';
      const isOrig = Boolean(a.audio_track?.audio_is_default || /original|default/i.test(disp));
      const key = `${lang}|${isOrig ? 'orig' : 'dub'}`;
      const score = (baseMime === 'audio/mp4' ? 1000000 : 0) + Number(a.bitrate || 0);
      if (!aMap.has(key) || score > aMap.get(key).score) {
        const label = (disp || (lang !== 'und' ? lang.toUpperCase() : 'Original')).trim();
        aMap.set(key, { f: a, score, lang, label, isOrig, baseMime, codecs });
      }
    }
    const chosenAudios = [...aMap.values()].sort((a, b) => (b.isOrig ? 1 : 0) - (a.isOrig ? 1 : 0));

    // 2) Видеодорожки (144p..2160p60: H.264 до 1080p -> VP9 -> AV1)
    const videoCandidates = adaptive.filter(f => f.has_video && !f.has_audio && Number(f.height || 0) >= 144);
    const vMap = new Map();
    for (const v of videoCandidates) {
      const h = Number(v.height || 0);
      const fps = Number(v.fps || 30);
      const label = fps > 35 ? `${h}p${Math.round(fps)}` : `${h}p`;
      const mimeRaw = String(v.mime_type || '');
      const baseMime = mimeRaw.split(';')[0].trim();
      const cm = mimeRaw.match(/codecs="([^"]+)"/);
      const codecs = cm ? cm[1] : '';
      const isAvc = codecs.startsWith('avc1');
      const isVp9 = /^vp0?9/i.test(codecs);
      const isAv1 = codecs.startsWith('av01');
      const codecBonus = (isAvc && h <= 1080) ? 30000000 : (isVp9 ? 20000000 : (isAv1 ? 5000000 : 10000000));
      const score = codecBonus + Number(v.bitrate || 0);
      if (!vMap.has(label) || score > vMap.get(label).score) {
        vMap.set(label, { f: v, label, height: h, fps, score, baseMime, codecs });
      }
    }
    const chosenVideos = [...vMap.values()].sort((a, b) => b.height - a.height || b.fps - a.fps);
    if (chosenVideos.length < 2 || !chosenAudios.length) {
      console.log(`[PERF] ${tag} ${id} too few formats (v=${chosenVideos.length}, a=${chosenAudios.length}) in ${apiMs}ms`);
      markFastClientResult(tag, false);
      return null;
    }

    const tDec = Date.now();
    const keyTagA = tag === 'web_emb' ? 'emba' : (tag === 'web_auth' ? 'autha' : 'weba');
    const keyTagV = tag === 'web_emb' ? 'embv' : (tag === 'web_auth' ? 'authv' : 'webv');
    let durSec = Number(infoObj?.basic_info?.duration || 0);

    const audioTracks = [];
    const dashAudioEntries = [];
    await Promise.all(chosenAudios.map(async (item, idx) => {
      const f = item.f;
      const u = await decipherOne(f);
      if (!u) return;
      if (!durSec && f.approx_duration_ms) durSec = Math.round(Number(f.approx_duration_ms) / 1000);
      const proxyUrl = cacheStream(`${id}_${keyTagA}_${f.itag}_${idx}`, u, baseHeaders, Number(f.content_length || 0));
      audioTracks[idx] = { label: item.label, url: proxyUrl };
      const initR = f.init_range || f.initRange;
      const idxR = f.index_range || f.indexRange;
      if (initR && idxR && item.baseMime && item.codecs) {
        dashAudioEntries[idx] = {
          itag: String(f.itag), repId: `${f.itag}_${idx}`,
          baseMime: item.baseMime, codecs: item.codecs, proxyUrl,
          lang: item.lang, label: item.label, isDefault: item.isOrig,
          bandwidth: Number(f.bitrate || 128000),
          initStart: initR.start, initEnd: initR.end,
          idxStart: idxR.start, idxEnd: idxR.end
        };
      }
    }));

    const cleanAudios = audioTracks.filter(Boolean);
    const audioUrl = cleanAudios[0]?.url || null;
    if (!audioUrl) {
      markFastClientResult(tag, false);
      return null;
    }

    const qualities = [];
    const dashVideoEntries = [];
    await Promise.all(chosenVideos.map(async (item, idx) => {
      const f = item.f;
      const u = await decipherOne(f);
      if (!u) return;
      if (!durSec && f.approx_duration_ms) durSec = Math.round(Number(f.approx_duration_ms) / 1000);
      const proxyUrl = cacheStream(`${id}_${keyTagV}_${f.itag}`, u, baseHeaders, Number(f.content_length || 0));
      const initR = f.init_range || f.initRange;
      const idxR = f.index_range || f.indexRange;
      qualities[idx] = {
        label: item.label,
        height: item.height,
        fps: Math.round(item.fps || 30),
        url: proxyUrl,
        adaptive: true,
        initEnd: Number(initR?.end || 0),
        idxEnd: Number(idxR?.end || 0)
      };
      if (initR && idxR && item.baseMime && item.codecs) {
        dashVideoEntries[idx] = {
          itag: String(f.itag), baseMime: item.baseMime, codecs: item.codecs, proxyUrl,
          bandwidth: Number(f.bitrate || 500000),
          width: Number(f.width || Math.round(item.height * 16 / 9)),
          height: item.height, fps: item.fps,
          initStart: initR.start, initEnd: initR.end,
          idxStart: idxR.start, idxEnd: idxR.end
        };
      }
    }));

    const cleanQualities = qualities.filter(Boolean);
    if (cleanQualities.length < 2) {
      markFastClientResult(tag, false);
      return null;
    }
    const decMs = Date.now() - tDec;

    const tHead = Date.now();
    const targetV = cleanQualities.find(q => q.height <= prefQuality) || cleanQualities[cleanQualities.length - 1];
    const vBytes = isPreload ? 524288 : 1048576;
    const aBytes = isPreload ? 131072 : 262144;
    startPrefixWarm(audioUrl, aBytes);
    const warmV = startPrefixWarm(targetV.url, vBytes);
    const vOk = warmV ? await warmV.waitHeader() : false;
    if (!vOk) {
      console.log(`[PERF] ${tag} ${id} stream rejected (HTTP ${warmV?.httpStatus || 'ERR'}) in ${Date.now() - tHead}ms`);
      markFastClientResult(tag, false);
      return null;
    }

    markFastClientResult(tag, true);
    const builtDash = buildDashFromEntries(id, durSec, dashVideoEntries.filter(Boolean), dashAudioEntries.filter(Boolean));
    const basic = infoObj?.basic_info || {};
    return {
      qualities: cleanQualities,
      audioUrl,
      audioTracks: cleanAudios,
      dashUrl: builtDash?.dashUrl || null,
      dashAudioMeta: builtDash?.dashAudioMeta || [],
      dashHeights: builtDash?.dashHeights || [],
      basicFallback: {
        title: basic.title || '',
        author: basic.author || '',
        channelId: basic.channel_id || '',
        avatar: '',
        subscribers: '',
        views: formatCount(basic.view_count),
        likes: formatCount(basic.like_count),
        published: '',
        description: basic.short_description || '',
        related: []
      },
      source: `${tag}[api=${apiMs}ms,dec=${decMs}ms,head=${Date.now() - tHead}ms]`
    };
  } catch (e) {
    console.log(`[PERF] ${tag} ${id} err=${e?.message || e} in ${Date.now() - t0}ms`);
    markFastClientResult(tag, false);
    return null;
  }
}

async function getStreamsFast(id, prefQuality = 720, isPreload = false) {
  const hit = ytiStreamCache.get(id);
  if (hit && Date.now() - hit.ts < 5 * 60 * 1000) return hit.val;

  let val = null;
  const raceFirst = (tasks) => new Promise((resolve) => {
    if (!tasks.length) return resolve(null);
    let left = tasks.length, done = false;
    for (const p of tasks) {
      Promise.resolve(p).then((r) => {
        if (!done && r && r.qualities && r.qualities.length) { done = true; resolve(r); }
        else if (--left === 0 && !done) resolve(null);
      }).catch(() => { if (--left === 0 && !done) resolve(null); });
    }
  });
  const wave1 = [];
  if (ytVr) wave1.push(resolveInnertubeClientStreams(id, ytVr, 'android_vr', prefQuality, isPreload));
  if (ytAuth && ytAuthReady) wave1.push(resolveInnertubeClientStreams(id, ytAuth, 'web_auth', prefQuality, isPreload));
  else if (ytPublic) wave1.push(resolveInnertubeClientStreams(id, ytPublic, 'web_pub', prefQuality, isPreload));
  val = await raceFirst(wave1);
  if (!val && ytPublic && ytAuth && ytAuthReady) val = await resolveInnertubeClientStreams(id, ytPublic, 'web_pub', prefQuality, isPreload);
  if (!val && ytFast) val = await resolveInnertubeClientStreams(id, ytFast, 'web_emb', prefQuality, isPreload);

  if (val && val.qualities.length) {
    if (ytiStreamCache.size > 50) ytiStreamCache.delete(ytiStreamCache.keys().next().value);
    ytiStreamCache.set(id, { ts: Date.now(), val });
    return val;
  }
  return null;
}

async function buildYtDlpVideoPayload(id, prefQ = 720, isBg = false) {
  const cachedReady = readyVideoCache.get(id);
  if (cachedReady && Date.now() - cachedReady.ts < 5 * 60 * 1000) {
    const pickV = cachedReady.val.qualities.find(q => q.height <= prefQ) || cachedReady.val.qualities[cachedReady.val.qualities.length - 1];
    if (pickV?.url) startPrefixWarm(pickV.url, isBg ? 524288 : 1048576);
    if (cachedReady.val.audioUrl) startPrefixWarm(cachedReady.val.audioUrl, isBg ? 131072 : 262144);
    return { payload: cachedReady.val, fromCache: true };
  }

  const [streamRes, infoRes] = await Promise.allSettled([
    getStreamsViaYtDlp(id, isBg),
    getBasicInfoCached(id)
  ]);

  if (streamRes.status !== 'fulfilled' || !streamRes.value.qualities.length) {
    throw new Error(streamRes.reason?.message || 'yt-dlp returned no formats');
  }

  const { qualities, audioUrl, audioTracks, data } = streamRes.value;
  const fallback = {
    title: data.title || '',
    author: data.uploader || data.channel || '',
    channelId: data.channel_id || '',
    avatar: '',
    subscribers: formatCount(data.channel_follower_count),
    views: formatCount(data.view_count),
    likes: formatCount(data.like_count),
    published: '',
    description: data.description || '',
    related: []
  };
  const details = infoRes.status === 'fulfilled'
    ? extractDetailsFromInfo(infoRes.value, fallback)
    : fallback;

  let dashUrl = null;
  let dashAudioMeta = [];
  let dashHeights = [];
  if (infoRes.status === 'fulfilled') {
    try {
      const built = buildDashManifest(id, data, infoRes.value, data.http_headers || {});
      if (built) {
        dashUrl = built.dashUrl;
        dashAudioMeta = built.dashAudioMeta;
        dashHeights = built.dashHeights || [];
      }
    } catch {}
  }

  const pickV = qualities.find(q => q.height <= prefQ) || qualities[qualities.length - 1];
  if (pickV?.url) startPrefixWarm(pickV.url, isBg ? 524288 : 1048576);
  if (audioUrl) startPrefixWarm(audioUrl, isBg ? 131072 : 262144);

  const payload = { ...details, qualities, audioUrl, audioTracks, dashUrl, dashAudioMeta, dashHeights };
  if (readyVideoCache.size > 40) readyVideoCache.delete(readyVideoCache.keys().next().value);
  readyVideoCache.set(id, { ts: Date.now(), val: payload });
  return { payload, fromCache: false };
}

app.get('/api/video/:id', async (req, res) => {
  const id = req.params.id;
  activeVideoRequests++;
  try {
    const forceOnline = req.query.online === '1';
    const offlineFile = !forceOnline ? findOfflineVideoFile(id) : null;
    if (offlineFile) {
      const infoRes = await Promise.allSettled([getVideoInfoCached(id)]);
      const offlineMeta = loadOfflineVideosMeta().find(v => v.id === id) || {};
      const fallback = { title: offlineMeta.title || id, author: offlineMeta.author || '', channelId: '', avatar: '', subscribers: '', views: 'Offline', likes: '', published: '', description: '', related: [] };
      const details = infoRes[0].status === 'fulfilled' ? extractDetailsFromInfo(infoRes[0].value, fallback) : fallback;
      const savedH = parseInt(String(offlineMeta.quality || '720'), 10) || 720;
      return res.json({
        ...details,
        qualities: [{ label: `Saved (${offlineMeta.quality || 'MP4'})`, height: savedH, url: `/api/offline/stream/${encodeURIComponent(id)}`, adaptive: false, isOfflineStream: true }],
        audioUrl: null,
        audioTracks: [],
        dashUrl: null,
        dashAudioMeta: [],
        isOffline: true,
        hasOnlineQualities: true
      });
    }

    const tStart = Date.now();
    const prefQ = Number(req.query.q) || 720;

    // 1) Мгновенный хит из прогретого кэша (0–5 мс!)
    const preReady = readyVideoCache.get(id);
    if (preReady && Date.now() - preReady.ts < 5 * 60 * 1000) {
      const pickV = preReady.val.qualities.find(q => q.height <= prefQ) || preReady.val.qualities[preReady.val.qualities.length - 1];
      if (pickV?.url) startPrefixWarm(pickV.url, 1048576);
      if (preReady.val.audioUrl) startPrefixWarm(preReady.val.audioUrl, 262144);
      console.log(`[PERF] video ${id} via PRELOAD_HIT (dash=${Boolean(preReady.val.dashUrl)}, q=${preReady.val.qualities.length}) in ${Date.now() - tStart}ms`);
      return res.json(preReady.val);
    }

    // 2) Прямой быстрый клиент в Node.js (web_pub / web_emb)
    const fast = await getStreamsFast(id, prefQ, false);
    if (fast && fast.qualities.length) {
      const cachedInfo = videoInfoCache.get(id);
      let details = fast.basicFallback || {};
      if (cachedInfo) {
        try {
          const full = await Promise.race([cachedInfo.promise, new Promise(r => setTimeout(() => r(null), 120))]);
          if (full) details = extractDetailsFromInfo(full, details);
        } catch {}
      }
      const payload = {
        ...details,
        qualities: fast.qualities,
        audioUrl: fast.audioUrl,
        audioTracks: fast.audioTracks,
        dashUrl: fast.dashUrl,
        dashAudioMeta: fast.dashAudioMeta,
        dashHeights: fast.dashHeights
      };
      readyVideoCache.set(id, { ts: Date.now(), val: payload });
      console.log(`[PERF] video ${id} via ${fast.source} (dash=${Boolean(fast.dashUrl)}, q=${fast.qualities.length}) in ${Date.now() - tStart}ms`);
      return res.json(payload);
    }

    // 3) Полный yt-dlp (подключается к уже идущему прогреву, если он запущен!)
    const { payload, fromCache } = await buildYtDlpVideoPayload(id, prefQ, false);
    console.log(`[PERF] video ${id} via ${fromCache ? 'yt-dlp_cache' : 'yt-dlp'} (dash=${Boolean(payload.dashUrl)}, q=${payload.qualities.length}) in ${Date.now() - tStart}ms`);
    res.json(payload);
  } catch (e) {
    console.error(`[PERF] video ${id} FAILED in ${Date.now() - tStart}ms:`, e?.message || e);
    res.status(500).json({ error: e.message });
  } finally {
    activeVideoRequests = Math.max(0, activeVideoRequests - 1);
  }
});



// ============================================================
// ФОНОВЫЙ ПРОГРЕВ ВИДИМЫХ ВИДЕО (VIEWPORT PRELOAD)
// ============================================================
const preloadedVideoIds = new Map();
const preloadQueue = [];
let preloadBusy = false;

async function processPreloadQueue() {
  if (preloadBusy) return;
  preloadBusy = true;
  try {
    while (preloadQueue.length) {
      if (activeVideoRequests > 0) break;
      const item = preloadQueue.shift();
      if (!item) continue;
      const { id, maxQuality } = item;
      const prevTs = preloadedVideoIds.get(id);
      if (prevTs && Date.now() - prevTs < 4 * 60 * 1000) continue;
      if (findOfflineVideoFile(id)) continue;

      preloadedVideoIds.set(id, Date.now());
      if (preloadedVideoIds.size > 60) {
        preloadedVideoIds.delete(preloadedVideoIds.keys().next().value);
      }

      try {
        const fast = await getStreamsFast(id, maxQuality || 720, true);
        if (fast && fast.qualities.length) {
          readyVideoCache.set(id, {
            ts: Date.now(),
            val: {
              ...(fast.basicFallback || {}),
              qualities: fast.qualities,
              audioUrl: fast.audioUrl,
              audioTracks: fast.audioTracks,
              dashUrl: fast.dashUrl,
              dashAudioMeta: fast.dashAudioMeta,
              dashHeights: fast.dashHeights
            }
          });
          console.log(`[PERF] preload ${id} READY via ${fast.source}`);
          continue;
        }
        if (activeVideoRequests > 0) break;
        const t0 = Date.now();
        const { payload } = await buildYtDlpVideoPayload(id, maxQuality || 720, true);
        console.log(`[PERF] preload ${id} READY via yt-dlp (dash=${Boolean(payload.dashUrl)}, q=${payload.qualities.length}) in ${Date.now() - t0}ms`);
      } catch {}
    }
  } finally {
    preloadBusy = false;
  }
}

app.post('/api/perf', (req, res) => {
  const b = req.body || {};
  console.log(`[PERF][CLIENT] ${b.id || ''} engine=${b.engine || ''} api=${b.apiMs || 0}ms load=${b.loadMs || 0}ms firstFrame=${b.firstFrameMs || 0}ms q=${b.qual || ''}`);
  res.status(204).end();
});

app.post('/api/preload', (req, res) => {
  const id = String(req.body?.videoId || '').replace(/[^a-zA-Z0-9_-]/g, '');
  const maxQuality = Number(req.body?.quality) || 720;
  if (id.length !== 11) return res.status(400).json({ ok: false });
  if (activeVideoRequests > 0) return res.json({ ok: true, skipped: 'busy' });

  const prevTs = preloadedVideoIds.get(id);
  if (prevTs && Date.now() - prevTs < 4 * 60 * 1000) {
    return res.json({ ok: true, cached: true });
  }

  // Держим очередь компактной (максимум 3 актуальных видимых ролика)
  const idx = preloadQueue.findIndex(x => x.id === id);
  if (idx !== -1) preloadQueue.splice(idx, 1);
  preloadQueue.unshift({ id, maxQuality });
  if (preloadQueue.length > 2) preloadQueue.pop();

  processPreloadQueue();
  res.json({ ok: true, queued: true });
});


// ============================================================
// SPONSORBLOCK, RETURN YOUTUBE DISLIKE, SUBTITLES (VTT), DOWNLOAD
// ============================================================
const sbCache = new Map();
app.get('/api/sponsorblock/:id', async (req, res) => {
  const id = req.params.id;
  const hit = sbCache.get(id);
  if (hit && Date.now() - hit.ts < 15 * 60 * 1000) return res.json({ segments: hit.segments });
  try {
    const cats = encodeURIComponent(JSON.stringify(['sponsor', 'selfpromo', 'interaction', 'intro', 'outro']));
    const ac = new AbortController();
    const t = setTimeout(() => ac.abort(), 4000);
    const r = await fetch(`https://sponsor.ajay.app/api/skipSegments?videoID=${encodeURIComponent(id)}&categories=${cats}`, { signal: ac.signal });
    clearTimeout(t);
    let segments = [];
    if (r.ok) {
      const arr = await r.json();
      if (Array.isArray(arr)) {
        segments = arr
          .filter(x => Array.isArray(x.segment) && x.segment.length === 2)
          .map(x => ({ start: x.segment[0], end: x.segment[1], category: x.category || 'sponsor', uuid: x.UUID || '' }));
      }
    }
    if (sbCache.size > 100) sbCache.delete(sbCache.keys().next().value);
    sbCache.set(id, { ts: Date.now(), segments });
    res.json({ segments });
  } catch {
    res.json({ segments: [] });
  }
});

const rydCache = new Map();
app.get('/api/ryd/:id', async (req, res) => {
  const id = req.params.id;
  const hit = rydCache.get(id);
  if (hit && Date.now() - hit.ts < 15 * 60 * 1000) return res.json(hit.val);
  try {
    const ac = new AbortController();
    const t = setTimeout(() => ac.abort(), 4000);
    const r = await fetch(`https://returnyoutubedislikeapi.com/votes?videoId=${encodeURIComponent(id)}`, { signal: ac.signal });
    clearTimeout(t);
    if (!r.ok) return res.json({ dislikes: null, formatted: '' });
    const j = await r.json();
    const val = {
      dislikes: typeof j.dislikes === 'number' ? j.dislikes : null,
      formatted: typeof j.dislikes === 'number' ? formatCount(j.dislikes) : ''
    };
    if (rydCache.size > 150) rydCache.delete(rydCache.keys().next().value);
    rydCache.set(id, { ts: Date.now(), val });
    res.json(val);
  } catch {
    res.json({ dislikes: null, formatted: '' });
  }
});

function decodeXmlEntities(str) {
  return String(str || '')
    .replace(/&amp;/g, '&')
    .replace(/&lt;/g, '<')
    .replace(/&gt;/g, '>')
    .replace(/&quot;/g, '"')
    .replace(/&#39;/g, "'")
    .replace(/&#(\d+);/g, (_, n) => String.fromCharCode(Number(n)))
    .replace(/<[^>]+>/g, '');
}

function parseJson3Cues(raw) {
  const j = JSON.parse(raw);
  const cues = [];
  for (const ev of (j.events || [])) {
    if (!ev.segs) continue;
    const text = ev.segs.map(x => x.utf8 || '').join('').replace(/\s+\n/g, '\n').trim();
    if (!text) continue;
    const start = Number(ev.tStartMs || 0) / 1000;
    const dur = Number(ev.dDurationMs || 2500) / 1000;
    cues.push({ start, end: start + Math.max(0.2, dur), text });
  }
  return cues;
}

function parseSrv1XmlCues(raw) {
  const cues = [];
  const re = /<text\s+start="([\d.]+)"(?:\s+dur="([\d.]+)")?[^>]*>([\s\S]*?)<\/text>/g;
  let m;
  while ((m = re.exec(raw)) !== null) {
    const start = parseFloat(m[1]);
    const dur = parseFloat(m[2] || '2.5');
    const text = decodeXmlEntities(m[3]).trim();
    if (text && !isNaN(start)) cues.push({ start, end: start + Math.max(0.2, dur), text });
  }
  return cues;
}

function parseServerVttCues(raw) {
  const cues = [];
  const toSec = (t) => {
    const p = t.trim().replace(',', '.').split(':');
    if (p.length === 3) return parseFloat(p[0]) * 3600 + parseFloat(p[1]) * 60 + parseFloat(p[2]);
    if (p.length === 2) return parseFloat(p[0]) * 60 + parseFloat(p[1]);
    return 0;
  };
  const blocks = String(raw || '').replace(/\r/g, '').split(/\n\n+/);
  for (const b of blocks) {
    const lines = b.split('\n').map(x => x.trim()).filter(Boolean);
    const idx = lines.findIndex(l => l.includes('-->'));
    if (idx === -1) continue;
    const parts = lines[idx].split('-->');
    const start = toSec(parts[0]);
    const end = toSec(parts[1].split(/\s+/)[0]);
    const text = decodeXmlEntities(lines.slice(idx + 1).join('\n')).trim();
    if (text && end > start) cues.push({ start, end, text });
  }
  return cues;
}

async function fetchCaptionCuesFromUrl(urlStr, fmtHint = '') {
  const hdrs = {
    'User-Agent': 'Mozilla/5.0 (Linux; Android 13; Mobile) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Mobile Safari/537.36',
    'Accept-Language': 'en-US,en;q=0.9,ru;q=0.8'
  };
  const tryRead = async (u, useAuth = false) => {
    const r = useAuth
      ? await ytAuth.session.http.fetch(u, { headers: hdrs })
      : await fetch(u, { headers: hdrs });
    if (!r.ok) return '';
    return await r.text();
  };

  const formats = fmtHint ? [fmtHint] : ['json3', 'vtt', 'srv1'];
  for (const useAuth of [false, true]) {
    for (const fmt of formats) {
      try {
        const u = new URL(urlStr);
        if (fmt) u.searchParams.set('fmt', fmt);
        const body = await tryRead(u.toString(), useAuth);
        if (!body || body.trim().length < 10) continue;
        let cues = [];
        if (body.trim().startsWith('{')) cues = parseJson3Cues(body);
        else if (body.includes('-->')) cues = parseServerVttCues(body);
        else if (body.includes('<text ')) cues = parseSrv1XmlCues(body);
        if (cues.length) return cues;
      } catch {}
    }
  }
  return [];
}

app.get('/api/captions/:key', async (req, res) => {
  const entry = captionCache.get(req.params.key);
  if (!entry) return res.status(404).json({ cues: [] });
  const baseUrl = typeof entry === 'string' ? entry : entry.baseUrl;
  const videoId = typeof entry === 'object' ? entry.videoId : '';
  const lang = typeof entry === 'object' ? entry.lang : '';

  let cues = await fetchCaptionCuesFromUrl(baseUrl);

  // Фоллбэк на ссылки субтитров из yt-dlp (если Innertube timedtext вернул 0 байт)
  if (!cues.length && videoId && videoDataCache.has(videoId)) {
    try {
      const yData = videoDataCache.get(videoId).val?.data;
      const pools = [yData?.subtitles, yData?.automatic_captions];
      for (const pool of pools) {
        if (!pool || cues.length) continue;
        const langKey = Object.keys(pool).find(k => k.toLowerCase() === lang.toLowerCase())
          || Object.keys(pool).find(k => k.toLowerCase().startsWith(lang.split('-')[0].toLowerCase()));
        const list = langKey ? pool[langKey] : null;
        if (!Array.isArray(list)) continue;
        const pick = list.find(x => x.ext === 'json3') || list.find(x => x.ext === 'vtt') || list.find(x => x.ext === 'srv1') || list[0];
        if (pick?.url) {
          cues = await fetchCaptionCuesFromUrl(pick.url, pick.ext === 'json3' ? 'json3' : (pick.ext === 'vtt' ? 'vtt' : ''));
        }
      }
    } catch {}
  }

  res.setHeader('Cache-Control', 'private, max-age=1800');
  res.json({ cues });
});

function getRetubeDownloadDir() {
  const candidates = [
    process.env.RETUBE_DOWNLOAD_DIR,
    path.join(process.env.LOCALAPPDATA || os.homedir(), 'ReTubeMusical2007', 'downloads'),
    path.join(os.homedir(), 'ReTubeMusical2007', 'downloads')
  ].filter(Boolean);
  for (const d of candidates) {
    try {
      fs.mkdirSync(d, { recursive: true });
      return d;
    } catch {}
  }
  return os.tmpdir();
}

function getOfflineVideosMetaPath() {
  return path.join(getRetubeDownloadDir(), '_offline_videos.json');
}

function loadOfflineVideosMeta() {
  try {
    const p = getOfflineVideosMetaPath();
    if (fs.existsSync(p)) {
      const arr = JSON.parse(fs.readFileSync(p, 'utf8'));
      if (Array.isArray(arr)) return arr;
    }
  } catch {}
  return [];
}

function saveOfflineVideosMeta(arr) {
  try {
    fs.writeFileSync(getOfflineVideosMetaPath(), JSON.stringify(arr, null, 2), 'utf8');
  } catch {}
}

function findOfflineVideoFile(id) {
  const dir = getRetubeDownloadDir();
  for (const ext of ['mp4', 'webm', 'mkv']) {
    const p = path.join(dir, `vid_${id}.${ext}`);
    try {
      if (fs.existsSync(p) && fs.statSync(p).size > 20000) return p;
    } catch {}
  }
  return null;
}

app.get('/api/offline/videos', (req, res) => {
  const meta = loadOfflineVideosMeta();
  const valid = meta.filter(v => findOfflineVideoFile(v.id)).map(v => {
    const fp = findOfflineVideoFile(v.id);
    let sizeMb = '';
    try { sizeMb = (fs.statSync(fp).size / (1024 * 1024)).toFixed(1) + ' MB'; } catch {}
    return { ...v, size: sizeMb };
  });
  res.json({ videos: valid, dir: getRetubeDownloadDir() });
});

app.delete('/api/offline/videos/:id', (req, res) => {
  const id = String(req.params.id || '').replace(/[^a-zA-Z0-9_-]/g, '');
  const fp = findOfflineVideoFile(id);
  if (fp) { try { fs.unlinkSync(fp); } catch {} }
  const meta = loadOfflineVideosMeta().filter(v => v.id !== id);
  saveOfflineVideosMeta(meta);
  res.json({ ok: true });
});

app.get('/api/offline/stream/:id', (req, res) => {
  const id = String(req.params.id || '').replace(/[^a-zA-Z0-9_-]/g, '');
  const fp = findOfflineVideoFile(id);
  if (!fp) return res.status(404).end();
  res.sendFile(fp);
});

const downloadJobs = new Map();

function runYtDlpWithProgress(args, onProgress) {
  return new Promise((resolve, reject) => {
    const child = spawn('yt-dlp', args, { stdio: ['ignore', 'pipe', 'pipe'] });
    let errBuf = '';
    const parseChunk = (buf) => {
      const txt = buf.toString('utf8');
      for (const line of txt.split(/\r?\n/)) {
        const m = line.match(/\[download\]\s+(\d+(?:\.\d+)?)%(?:\s+of\s+~?(\S+))?(?:\s+at\s+(\S+))?/);
        if (m) {
          onProgress({
            percent: Math.min(99, parseFloat(m[1])),
            total: m[2] || '',
            speed: m[3] || ''
          });
        } else if (/\[Merger\]|Merging formats/i.test(line)) {
          onProgress({ status: 'merging', percent: 99 });
        }
      }
    };
    child.stdout.on('data', parseChunk);
    child.stderr.on('data', (b) => { errBuf += b.toString('utf8'); parseChunk(b); });
    child.on('error', reject);
    child.on('close', (code) => {
      if (code === 0) resolve();
      else reject(new Error(errBuf.slice(-260) || `yt-dlp exit ${code}`));
    });
  });
}

app.post('/api/download/start', (req, res) => {
  const body = req.body || {};
  const id = String(body.videoId || '').replace(/[^a-zA-Z0-9_-]/g, '');
  if (id.length !== 11) return res.status(400).json({ error: 'Invalid video ID' });

  const mode = body.mode === 'audio' ? 'audio' : 'video';
  const target = body.target === 'cache' ? 'cache' : 'downloads';
  const qual = Math.min(2160, Math.max(144, parseInt(body.quality, 10) || 720));
  const title = String(body.title || id).trim();
  const author = String(body.author || '').trim();
  const safeName = title.replace(/[\\/:*?"<>|]/g, '_').slice(0, 70).trim() || id;

  const jobId = `dl_${id}_${Date.now()}`;
  const job = {
    jobId, videoId: id, mode, target, quality: qual, title,
    status: 'downloading', percent: 0, speed: '', total: '',
    filePath: '', downloadName: '', error: ''
  };
  downloadJobs.set(jobId, job);
  if (downloadJobs.size > 25) downloadJobs.delete(downloadJobs.keys().next().value);

  res.json({ ok: true, jobId });

  (async () => {
    const outDir = target === 'cache' ? getRetubeDownloadDir() : os.tmpdir();
    const prefix = target === 'cache' ? `vid_${id}` : `rt_${jobId}`;
    const outTpl = path.join(outDir, `${prefix}.%(ext)s`);
    const videoUrl = `https://www.youtube.com/watch?v=${id}`;
    const cookiesFile = findRetubeCookiesFile();

    const fmt = mode === 'audio'
      ? 'bestaudio[ext=m4a]/bestaudio/best'
      : `bestvideo[height<=${qual}][ext=mp4]+bestaudio[ext=m4a]/best[height<=${qual}][ext=mp4]/best[ext=mp4]/best`;

    const baseArgs = ['--newline', '--no-warnings', '--no-playlist', '-f', fmt, '-o', outTpl];
    if (mode === 'video') baseArgs.push('--merge-output-format', 'mp4');

    const attempts = cookiesFile
      ? [[...baseArgs, '--cookies', cookiesFile, videoUrl], [...baseArgs, videoUrl]]
      : [[...baseArgs, videoUrl]];

    let ok = false;
    let lastErr = '';
    for (const args of attempts) {
      try {
        await runYtDlpWithProgress(args, (p) => Object.assign(job, p));
        ok = true;
        break;
      } catch (e) {
        lastErr = e.message || String(e);
      }
    }

    if (!ok) {
      job.status = 'error';
      job.error = lastErr || 'Download failed';
      return;
    }

    let foundFile = null;
    try {
      const files = fs.readdirSync(outDir).filter(f => f.startsWith(`${prefix}.`) && !f.endsWith('.part'));
      if (files.length) foundFile = path.join(outDir, files[0]);
    } catch {}

    if (!foundFile || !fs.existsSync(foundFile)) {
      job.status = 'error';
      job.error = 'Output file not found';
      return;
    }

    const ext = path.extname(foundFile) || (mode === 'audio' ? '.m4a' : '.mp4');
    job.filePath = foundFile;
    job.downloadName = `${safeName}${ext}`;
    job.percent = 100;
    job.status = 'done';

    if (target === 'cache' && mode === 'video') {
      const meta = loadOfflineVideosMeta().filter(v => v.id !== id);
      meta.unshift({
        id, title, author, quality: qual + 'p',
        thumb: `https://i.ytimg.com/vi/${id}/hq720.jpg`,
        savedAt: Date.now()
      });
      saveOfflineVideosMeta(meta);
    }
  })();
});

app.get('/api/download/status/:jobId', (req, res) => {
  const job = downloadJobs.get(req.params.jobId);
  if (!job) return res.status(404).json({ error: 'Job not found' });
  res.json({
    jobId: job.jobId, status: job.status, percent: job.percent,
    speed: job.speed, total: job.total, target: job.target,
    mode: job.mode, title: job.title, error: job.error
  });
});

app.get('/api/download/file/:jobId', (req, res) => {
  const job = downloadJobs.get(req.params.jobId);
  if (!job || job.status !== 'done' || !job.filePath || !fs.existsSync(job.filePath)) {
    return res.status(404).send('File not ready');
  }
  const fp = job.filePath;
  const shouldClean = job.target !== 'cache';
  const cleanup = () => {
    if (shouldClean) {
      try { if (fs.existsSync(fp)) fs.unlinkSync(fp); } catch {}
      downloadJobs.delete(job.jobId);
    }
  };
  res.on('close', cleanup);
  res.download(fp, job.downloadName, () => cleanup());
});

app.get('/api/comments/:id', async (req, res) => {
  try {
    const thread = await ytPublic.getComments(req.params.id);
    const items = (thread.contents || []).slice(0, 30).map(c => {
      const cm = c.comment || c;
      return {
        author: cm.author?.name || 'User',
        avatar: fixUrl(cm.author?.best_thumbnail?.url || bestAvatar(cm.author?.thumbnails) || ''),
        text: getText(cm.content),
        likes: getText(cm.vote_count) || '',
        published: getText(cm.published) || ''
      };
    }).filter(c => c.text);
    res.json({ count: getText(thread.header?.count) || String(items.length), items });
  } catch {
    res.json({ count: '0', items: [] });
  }
});

// Кеш аватарок и ID каналов
const channelMetaCache = new Map();

function findChannelRenderer(node) {
  if (!node || typeof node !== 'object') return null;
  if (Array.isArray(node)) {
    for (const item of node) { const r = findChannelRenderer(item); if (r) return r; }
    return null;
  }
  if (node.channelRenderer) return node.channelRenderer;
  for (const k of Object.keys(node)) {
    const r = findChannelRenderer(node[k]);
    if (r) return r;
  }
  return null;
}

async function resolveChannelMeta(name) {
  const key = (name || '').trim().toLowerCase();
  if (!key) return null;
  if (channelMetaCache.has(key)) return channelMetaCache.get(key);
  try {
    const r = await ytPublic.actions.execute('/search', { query: name, params: 'EgIQAg==' });
    const ch = findChannelRenderer(r.data);
    if (ch) {
      const meta = {
        channelId: ch.channelId || '',
        avatar: bestAvatar(ch.thumbnail?.thumbnails)
      };
      if (channelMetaCache.size > 500) channelMetaCache.delete(channelMetaCache.keys().next().value);
      channelMetaCache.set(key, meta);
      return meta;
    }
  } catch {}
  return null;
}

const videoAuthorCache = new Map();

app.get('/api/avatar', async (req, res) => {
  let name = (req.query.name || '').trim();
  const vid = (req.query.videoId || '').trim();

  if (!name && vid) {
    if (videoAuthorCache.has(vid)) {
      name = videoAuthorCache.get(vid);
    } else {
      try {
        const r = await fetch('https://www.youtube.com/oembed?url=https://www.youtube.com/watch?v=' + encodeURIComponent(vid) + '&format=json');
        if (r.ok) {
          const j = await r.json();
          name = (j.author_name || '').trim();
          if (name) {
            if (videoAuthorCache.size > 500) videoAuthorCache.delete(videoAuthorCache.keys().next().value);
            videoAuthorCache.set(vid, name);
          }
        }
      } catch {}
    }
  }

  if (!name) return res.json({ author: '', avatar: '', channelId: '' });
  const meta = await resolveChannelMeta(name);
  res.json({ author: name, avatar: meta?.avatar || '', channelId: meta?.channelId || '' });
});

// Страница канала (по ID или имени автора)
app.get('/api/channel', async (req, res) => {
  try {
    let id = (req.query.id || '').trim();
    const name = (req.query.name || '').trim();

    if (!id && name) {
      const meta = await resolveChannelMeta(name);
      if (meta?.channelId) id = meta.channelId;
    }
    if (!id) return res.status(404).json({ error: 'Channel not found' });

    const [vidRaw, shortsRaw, plRaw, chInfo] = await Promise.allSettled([
      ytPublic.actions.execute('/browse', { browseId: id, params: 'EgZ2aWRlb3PyBgQKAjoA' }),
      ytPublic.actions.execute('/browse', { browseId: id, params: 'EgZzaG9ydHPyBgUKA5oBAA==' }),
      ytPublic.actions.execute('/browse', { browseId: id, params: 'EglwbGF5bGlzdHPyBgQKAkIA' }),
      ytPublic.getChannel(id)
    ]);

    const ch = chInfo.status === 'fulfilled' ? chInfo.value : null;
    const meta = ch?.metadata || {};
    const header = ch?.header || {};

    const avatar = fixUrl(
      bestAvatar(meta.avatar) ||
      bestAvatar(header.author?.thumbnails) ||
      bestAvatar(header.content?.image?.avatar?.image) || ''
    );
    const banner = fixUrl(
      bestAvatar(header.banner) ||
      bestAvatar(header.content?.banner?.image) || ''
    );
    const title = meta.title || header.author?.name || name || 'Channel';
    const subs =
      header.subscribers?.text ||
      header.content?.metadata?.metadata_rows?.[1]?.metadata_parts?.[0]?.text?.text || '';
    const handle =
      header.channel_handle?.text ||
      header.content?.metadata?.metadata_rows?.[0]?.metadata_parts?.[0]?.text?.text || '';

    const fillAuthor = (arr) => arr.map(v => ({
      ...v,
      author: v.author || title,
      channelId: v.channelId || id,
      avatar: v.avatar || avatar
    }));

    const videos = vidRaw.status === 'fulfilled' ? fillAuthor(uniqueById(extractRawVideos(vidRaw.value.data))) : [];
    const shorts = shortsRaw.status === 'fulfilled' ? fillAuthor(uniqueById(extractRawVideos(shortsRaw.value.data))) : [];
    const playlists = plRaw.status === 'fulfilled' ? uniqueById(extractRawPlaylists(plRaw.value.data)) : [];

    res.json({ id, title, handle, subscribers: subs, description: meta.description || '', avatar, banner, videos, shorts, playlists, isSubscribed: subscribedChannelIds.has(id) });
  } catch (e) {
    console.error('[CHANNEL ERROR]', e);
    res.status(500).json({ error: e.message });
  }
});

// Подписки из аккаунта
app.get('/api/subscriptions', async (req, res) => {
  try {
    const cont = req.query.continuation;
    const payload = cont ? { continuation: cont } : { browseId: 'FEsubscriptions' };
    const response = await ytAuth.actions.execute('/browse', payload);
    res.json({
      videos: uniqueById(extractRawVideos(response.data)),
      continuation: extractContinuation(response.data)
    });
  } catch (e) {
    res.status(500).json({ error: e.message });
  }
});

// История просмотров из аккаунта
app.get('/api/history', async (req, res) => {
  try {
    const cont = req.query.continuation;
    const payload = cont ? { continuation: cont } : { browseId: 'FEhistory' };
    const response = await ytAuth.actions.execute('/browse', payload);
    res.json({
      videos: uniqueById(extractRawVideos(response.data)),
      continuation: extractContinuation(response.data)
    });
  } catch (e) {
    res.status(500).json({ error: e.message });
  }
});

// Профиль и плейлисты аккаунта
app.get('/api/profile', async (req, res) => {
  try {
    const [accRes, libRes] = await Promise.allSettled([
      ytAuth.account.getInfo(),
      ytAuth.actions.execute('/browse', { browseId: 'FElibrary' })
    ]);

    let account = { name: 'My Google Account', handle: '', avatar: '' };
    if (accRes.status === 'fulfilled' && accRes.value) {
      const a = accRes.value.contents?.contents?.[0] || accRes.value;
      const name = getText(a.account_name) || getText(a.name) || account.name;
      const handle = getText(a.channel_handle) || getText(a.email) || '';
      const avatar = bestAvatar(a.account_photo || a.photo || []);
      account = { name, handle, avatar };
    }

    let playlists = [];
    if (libRes.status === 'fulfilled' && libRes.value?.data) {
      playlists = uniqueById(extractRawPlaylists(libRes.value.data));
    }

    // Гарантируем наличие быстрых плейлистов аккаунта
    const defaults = [
      { id: 'LL', title: 'Liked Videos', count: 'Private', thumb: '' },
      { id: 'WL', title: 'Watch Later', count: 'Private', thumb: '' }
    ];
    for (const d of defaults) {
      if (!playlists.some(p => p.id === d.id)) playlists.unshift(d);
    }

    const needThumb = playlists.filter(p => !p.thumb).slice(0, 10);
    if (needThumb.length) {
      await Promise.allSettled(needThumb.map(async (p) => {
        const t = await resolvePlaylistThumb(p.id);
        if (t) p.thumb = t;
      }));
    }

    res.json({ account, playlists });
  } catch (e) {
    res.status(500).json({ error: e.message });
  }
});

// Видео внутри плейлиста (с полной подгрузкой через continuation)
app.get('/api/playlist/:id', async (req, res) => {
  const rawId = req.params.id;
  const cont = req.query.continuation;

  if (cont) {
    try {
      const r = await ytAuth.actions.execute('/browse', { continuation: cont });
      const videos = uniqueById(extractRawVideos(r.data));
      if (videos.length) {
        return res.json({ videos, continuation: extractContinuation(r.data, true) });
      }
    } catch {}
    try {
      const r2 = await ytPublic.actions.execute('/browse', { continuation: cont });
      return res.json({
        videos: uniqueById(extractRawVideos(r2.data)),
        continuation: extractContinuation(r2.data, true)
      });
    } catch (e) {
      return res.status(500).json({ error: e.message });
    }
  }

  const browseId = rawId.startsWith('VL') ? rawId : 'VL' + rawId;
  try {
    const r = await ytAuth.actions.execute('/browse', { browseId });
    const videos = uniqueById(extractRawVideos(r.data));
    const title =
      getText(r.data?.header?.playlistHeaderRenderer?.title) ||
      getText(r.data?.metadata?.playlistMetadataRenderer?.title) ||
      (rawId === 'LL' ? 'Liked Videos' : rawId === 'WL' ? 'Watch Later' : 'Playlist');
    if (videos.length) {
      return res.json({ title, videos, continuation: extractContinuation(r.data, true) });
    }
  } catch {}

  try {
    const pl = await ytPublic.getPlaylist(rawId);
    res.json({
      title: pl.info?.title || 'Playlist',
      videos: uniqueById(extractRawVideos(pl.page || pl)),
      continuation: extractContinuation(pl.page || pl, true)
    });
  } catch (e) {
    res.status(500).json({ error: e.message });
  }
});

let ytInitRunning = false;
let ytInitTimer = null;
async function initYouTubeLoop() {
  if (ytInitRunning || (ytPublicReady && ytAuthReady)) return;
  if (ytInitTimer) { clearTimeout(ytInitTimer); ytInitTimer = null; }
  ytInitRunning = true;
  try {
    await initYouTube();
  } catch (e) {
    ytInitErr = e?.cause?.message || e?.message || String(e);
    console.error('[MYTUBE] init failed, retry in 5s:', ytInitErr);
    ytInitTimer = setTimeout(() => { ytInitTimer = null; initYouTubeLoop(); }, 5000);
  } finally {
    ytInitRunning = false;
  }
}


app.listen(PORT, '0.0.0.0', () => {
  console.log('[MYTUBE] Server listening on http://127.0.0.1:' + PORT);
  syncBypassRoutesFromFlask();
  setInterval(syncBypassRoutesFromFlask, 30000);
  initYouTubeLoop();
});
