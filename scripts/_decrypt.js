/**
 * 解密 WorkBuddy 客户端登录态中的受保护字段（Windows）。
 *
 * 新版客户端（>= 5.9.x）把 workbuddy-desktop.info 里的 accessToken / nickname 等
 * 敏感字段加密成 {$wbEncrypted: 1, envelope: "<base64>"} 形式（sym-v1 套件）。
 * 主密钥由 Electron 原生模块 electron_browser_workbuddy_storage 提供，
 * 只能在 Electron 自己的 Node 运行时里拿到，因此本脚本必须这样执行：
 *
 *   ELECTRON_RUN_AS_NODE=1 "<WorkBuddy.exe>" _decrypt.js
 *
 * 输出：stdout 一行 JSON {ok, token, uid, domain, nickname}
 * 安全：token 只输出到 stdout 给父进程使用，不写文件、不打印到日志。
 */
'use strict';

const crypto = require('crypto');
const fs = require('fs');
const os = require('os');
const path = require('path');

const AAD_PREFIX = Buffer.from('WB-AAD\0', 'ascii');
const FRAMING_CODE = { file: 'WBEF1', field: 'WBEV1', record: 'WBER1', stream: 'WBES1' };
const FRAMING_BYTE = { file: 1, field: 2, record: 3, stream: 4 };

function fail(msg) {
  process.stdout.write(JSON.stringify({ ok: false, error: msg }) + '\n');
  process.exit(2);
}

function lenPrefixed(str) {
  const body = Buffer.from(str, 'utf8');
  const len = Buffer.allocUnsafe(4);
  len.writeUInt32BE(body.length, 0);
  return Buffer.concat([len, body]);
}

function uint32(n) {
  const b = Buffer.allocUnsafe(4);
  b.writeUInt32BE(n, 0);
  return b;
}

function buildAad(keyId, suite, framing, scheme) {
  return Buffer.concat([
    AAD_PREFIX,
    Buffer.from([1]),
    lenPrefixed(FRAMING_CODE[framing]),
    lenPrefixed(scheme || 'sym-v1'),
    uint32(suite),
    lenPrefixed(keyId),
    Buffer.from([FRAMING_BYTE[framing]]),
    Buffer.from([0]), // sequence: 未使用
    Buffer.from([0]), // final: 未使用
  ]);
}

function isWrapper(v) {
  return !!v && typeof v === 'object' && !Array.isArray(v) && v.$wbEncrypted === 1 && typeof v.envelope === 'string';
}

function deriveKey() {
  const binding = process._linkedBinding('electron_browser_workbuddy_storage');
  if (!binding || typeof binding.loggerGet !== 'function') throw new Error('原生存储绑定不可用');
  const raw = binding.loggerGet();
  const payload = typeof raw === 'string' ? JSON.parse(raw) : raw;
  if (!payload || payload.version !== 1 || typeof payload.atRestSecretKey !== 'string') {
    throw new Error('密钥载荷格式不符合预期');
  }
  const key = crypto.createHash('sha256').update(payload.atRestSecretKey, 'utf8').digest();
  const keyId = crypto.createHash('sha256').update(key).digest('hex').slice(0, 16);
  return { key, keyId };
}

function openField(envelopeBase64, material, framing) {
  if (Buffer.from(envelopeBase64, 'base64').toString('base64') !== envelopeBase64) {
    throw new Error('envelope 不是规范 base64');
  }
  const env = JSON.parse(Buffer.from(envelopeBase64, 'base64').toString('utf8'));
  if (!isWrapper({ $wbEncrypted: 1, envelope: envelopeBase64 })) throw new Error('字段不是加密包装');
  if (env.keyId !== material.keyId) throw new Error(`keyId 不匹配（期望 ${material.keyId}，实际 ${env.keyId}）`);
  const scheme = env.scheme === undefined || env.scheme === null ? 'sym-v1' : env.scheme;
  if (scheme !== 'sym-v1') throw new Error(`暂不支持的加密套件: ${scheme}`);
  const decipher = crypto.createDecipheriv('aes-256-gcm', material.key, Buffer.from(env.nonce, 'base64'), {
    authTagLength: 16,
  });
  decipher.setAAD(buildAad(env.keyId, env.suite, framing || 'field', scheme));
  decipher.setAuthTag(Buffer.from(env.authTag, 'base64'));
  const plain = Buffer.concat([decipher.update(Buffer.from(env.ciphertext, 'base64')), decipher.final()]);
  return plain.toString('utf8');
}

function authFilePath() {
  const local = process.env.LOCALAPPDATA || path.join(os.homedir(), 'AppData', 'Local');
  const win = path.join(local, 'CodeBuddyExtension', 'Data', 'Public', 'auth', 'workbuddy-desktop.info');
  const mac = path.join(os.homedir(), 'Library', 'Application Support', 'CodeBuddyExtension', 'Data', 'Public', 'auth', 'workbuddy-desktop.info');
  const linux = path.join(os.homedir(), '.config', 'CodeBuddyExtension', 'Data', 'Public', 'auth', 'workbuddy-desktop.info');
  for (const p of [win, mac, linux]) {
    if (fs.existsSync(p)) return p;
  }
  throw new Error('未找到 workbuddy-desktop.info');
}

function main() {
  const file = authFilePath();
  const raw = JSON.parse(fs.readFileSync(file, 'utf8'));
  const auth = raw.auth || {};
  const account = raw.account || {};
  const uid = String(account.uid || '');
  const domain = String(auth.domain || 'www.workbuddy.cn');

  let token = auth.accessToken || auth.token || auth.access_token || '';
  let nickname = account.nickname || '';

  if (isWrapper(token) || isWrapper(nickname)) {
    const material = deriveKey();
    if (isWrapper(token)) token = openField(token.envelope, material, 'field');
    if (isWrapper(nickname)) nickname = openField(nickname.envelope, material, 'field');
  }

  if (!token || typeof token !== 'string') throw new Error('未能解出 accessToken');
  process.stdout.write(JSON.stringify({ ok: true, token, uid, domain, nickname }) + '\n');
}

try {
  main();
} catch (e) {
  fail((e && e.message) || String(e));
}
