/*
 * Clés de l'utilisateur, calculées dans le navigateur (PLAN_v2.md D20).
 * Le mot de passe ne quitte JAMAIS cette page : seules des clés publiques et des
 * signatures sont envoyées au serveur.
 *
 * Dépend de : tweetnacl (window.nacl) et hash-wasm (window.hashwasm).
 */
(function () {
  "use strict";

  const STORAGE_KEY = "pad.keys";
  const CODE_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"; // même alphabet que le serveur

  const enc = new TextEncoder();

  function b64e(bytes) {
    let s = "";
    for (let i = 0; i < bytes.length; i++) s += String.fromCharCode(bytes[i]);
    return btoa(s);
  }

  function b64d(text) {
    const s = atob(text);
    const out = new Uint8Array(s.length);
    for (let i = 0; i < s.length; i++) out[i] = s.charCodeAt(i);
    return out;
  }

  /* JSON canonique, identique à apps/shared/crypto.py canonical_json :
     clés triées, pas d'espaces, entiers seulement. */
  function canonical(value) {
    if (value === null || typeof value === "boolean" || typeof value === "string") {
      return JSON.stringify(value);
    }
    if (typeof value === "number") {
      if (!Number.isInteger(value)) throw new Error("crypto.float_in_payload");
      return JSON.stringify(value);
    }
    if (Array.isArray(value)) return "[" + value.map(canonical).join(",") + "]";
    if (typeof value === "object") {
      // Tri par point de code (comme Python), pas selon la langue.
      const keys = Object.keys(value).sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));
      return "{" + keys.map((k) => JSON.stringify(k) + ":" + canonical(value[k])).join(",") + "}";
    }
    throw new Error("crypto.unsupported_type");
  }

  function canonicalBytes(value) {
    return enc.encode(canonical(value));
  }

  /* Argon2id(mot de passe, sel) -> 64 octets -> clé de signature + clé de chiffrement. */
  async function deriveKeys(password, saltB64, params) {
    if (!params || params.alg !== "argon2id" || params.v !== 1) throw new Error("auth.bad_kdf_params");
    const seed = await window.hashwasm.argon2id({
      password: password.normalize("NFC"),
      salt: b64d(saltB64),
      parallelism: params.p,
      iterations: params.t,
      memorySize: params.m,
      hashLength: params.len,
      outputType: "binary",
    });
    const sign = window.nacl.sign.keyPair.fromSeed(seed.slice(0, 32));
    const box = window.nacl.box.keyPair.fromSecretKey(seed.slice(32, 64));
    seed.fill(0);
    return { sign, box };
  }

  /* Code de récupération : 128 bits aléatoires, écrits en groupes de 4 caractères. */
  function newRecoveryCode() {
    const bytes = window.nacl.randomBytes(16);
    let bits = 0, value = 0, out = "";
    for (const byte of bytes) {
      value = (value << 8) | byte;
      bits += 8;
      while (bits >= 5) {
        out += CODE_ALPHABET[(value >>> (bits - 5)) & 31];
        bits -= 5;
      }
    }
    if (bits > 0) out += CODE_ALPHABET[(value << (5 - bits)) & 31];
    return out.match(/.{1,4}/g).join("-");
  }

  function normalizeRecoveryCode(code) {
    return code.toUpperCase().replace(/[^0-9A-Z]/g, "");
  }

  function recoveryKeyPair(code) {
    const digest = window.nacl.hash(enc.encode("pad-recovery:" + normalizeRecoveryCode(code)));
    return window.nacl.sign.keyPair.fromSeed(digest.slice(0, 32));
  }

  function newSalt() {
    return b64e(window.nacl.randomBytes(16));
  }

  function sign(secretKey, bytes) {
    return b64e(window.nacl.sign.detached(bytes, secretKey));
  }

  /* Clés gardées le temps de l'onglet seulement (fermer l'onglet = les oublier). */
  function remember(userId, username, keys) {
    sessionStorage.setItem(STORAGE_KEY, JSON.stringify({
      user_id: userId,
      username: username,
      sign_sk: b64e(keys.sign.secretKey),
      box_sk: b64e(keys.box.secretKey),
    }));
  }

  /* Les clés de l'onglet correspondent-elles au compte connecté ? (clés publiques posées sur <body>) */
  function matchesAccount(keys) {
    const ds = document.body.dataset;
    if (!ds.signPk || !ds.boxPk) return true;
    return b64e(keys.sign.publicKey) === ds.signPk && b64e(keys.box.publicKey) === ds.boxPk;
  }

  /* Clés gardées dans l'onglet, ou null si absentes / d'un autre compte (alors oubliées). */
  function stored() {
    const raw = sessionStorage.getItem(STORAGE_KEY);
    if (!raw) return null;
    try {
      const p = JSON.parse(raw);
      const keys = {
        sign: window.nacl.sign.keyPair.fromSecretKey(b64d(p.sign_sk)),
        box: window.nacl.box.keyPair.fromSecretKey(b64d(p.box_sk)),
      };
      if (matchesAccount(keys)) return keys;
    } catch (e) { /* abîmées */ }
    forget();
    return null;
  }

  function forget() {
    sessionStorage.removeItem(STORAGE_KEY);
  }

  /* Force approximative du mot de passe, de 0 à 4. */
  function strength(password) {
    let score = 0;
    if (password.length >= 12) score++;
    if (password.length >= 16) score++;
    const classes = [/[a-z]/, /[A-Z]/, /[0-9]/, /[^A-Za-z0-9]/].filter((r) => r.test(password)).length;
    if (classes >= 2) score++;
    if (classes >= 3 && password.length >= 12) score++;
    return Math.min(score, 4);
  }

  window.PadKeys = {
    b64e, b64d, canonical, canonicalBytes, deriveKeys, newRecoveryCode, recoveryKeyPair,
    newSalt, sign, remember, forget, strength, matchesAccount, stored,
  };
})();
