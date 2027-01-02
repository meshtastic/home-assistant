// SPDX-FileCopyrightText: 2026 Meshtastic Home Assistant contributors
//
// SPDX-License-Identifier: MIT

// Mesh Chat panel: read and send Meshtastic channel and direct messages through a gateway.
// Plain web component without external dependencies, styled with Home Assistant theme variables.

// Home Assistant loads this file as a module with the cache buster of ha_frontend/version.py (?v=...). The styles
// are separate files next to it, loaded once and shared by the panel and the markers on the map.
const MODULE_URL = new URL(import.meta.url);
const PANEL_BUILD = MODULE_URL.searchParams.get("v") || "dev"; // shown in the gateway details
const loadStyleSheet = async (file) => {
  const url = new URL(file, MODULE_URL);
  url.search = MODULE_URL.search;
  const response = await fetch(url);
  if (!response.ok) throw new Error(`${file}: ${response.status}`);
  const sheet = new CSSStyleSheet();
  sheet.replaceSync(await response.text());
  return sheet;
};
const PANEL_STYLES = loadStyleSheet("chat-panel.css");
const MARKER_STYLES = loadStyleSheet("chat-map-marker.css");
const STORAGE_KEY = "meshtastic-chat";
const HISTORY_LIMIT = 200;
const ERR_CONNECTION_LOST = 3; // of home-assistant-js-websocket
const TARGET_REFRESH_MS = 120 * 1000;
const ENTRY_RELOAD_MS = 60 * 1000; // for an entry that is loaded again, with the restart of its node
const TARGET_RETRY_MS = 10 * 1000;
const TOOLTIP_DELAY_MS = 350;
const OFFLINE_TEXT = "The gateway is not connected. History is still available.";
const CHANNEL_GONE_TEXT = "The gateway no longer has this channel.";
const TARGETS_LOADING_TEXT = "Waiting for the channels and nodes of the gateway. History is still available.";
const NO_SLOT_TEXT = "All channel slots are in use. You can create this channel as soon as one is free.";

const STATUS_ICONS = {
  sending: { icon: "mdi:clock-outline", label: "Sending" },
  sent: { icon: "mdi:check", label: "Sent – heard by the mesh" },
  delivered: { icon: "mdi:check-all", label: "Delivered – acknowledged by the recipient" },
  no_ack: { icon: "mdi:help-circle-outline", label: "Sent – no acknowledgement received" },
  failed: { icon: "mdi:alert-circle-outline", label: "Failed" },
};

const TELEMETRY_TYPES = [
  ["device_metrics", "Device metrics"],
  ["environment_metrics", "Environment"],
  ["power_metrics", "Power"],
  ["air_quality_metrics", "Air quality"],
];

const NODE_REQUESTS = {
  telemetry: { icon: "mdi:chart-box-outline", label: "Request telemetry", busy: "Requesting telemetry…" },
  position: { icon: "mdi:crosshairs-gps", label: "Request position", busy: "Requesting position…" },
  traceroute: { icon: "mdi:map-marker-path", label: "Traceroute", busy: "Tracing the route…" },
};

const COMPASS = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"];

const KEY_CHOICES = [
  ["keep", "Keep the current key"],
  ["random", "New random AES-256 key"],
  ["random128", "New random AES-128 key"],
  ["default", "Default key (public, anyone can read)"],
  ["none", "No encryption"],
  ["custom", "Enter a key (base64)"],
];
const RANDOM_KEY_BYTES = { random: 32, random128: 16 };
// the key that the firmware uses for the one-byte key 1 (defaultpsk)
const DEFAULT_KEY = "\xd4\xf1\xbb\x3a\x20\x29\x07\x59\xf0\xbc\xff\xab\xcf\x4e\x69\x01";
// the emoji of the picker; a message is limited in bytes and these take 3 to 7 of them each
const EMOJI_GROUPS = [
  ["Smileys", "😀 😃 😄 😁 😆 😅 😂 🤣 🙂 😉 😊 😇 😍 😘 😋 😎 🤔 😐 😴 😢 😭 😡 😱 🥶 🥵"],
  ["Gestures", "👍 👎 👌 ✌️ 🤞 🤝 👏 🙌 🙏 💪 👋 ☝️ 👀"],
  ["Hearts and symbols", "❤️ 🧡 💛 💚 💙 💜 🖤 💔 💯 ✨ 🔥 ⭐ 🎉"],
  ["Outdoors and travel", "⛰️ 🏔️ 🥾 🏕️ 🌲 🌳 🌄 🌅 🧭 🔦 🚶 🚴 🚗 🚁 ✈️ 🏠 📍 🗺️"],
  ["Weather", "☀️ ⛅ ☁️ 🌧️ ⛈️ ❄️ 🌨️ 💨 🌈 🌡️"],
  ["Radio and things", "📡 📻 📶 🔋 📱 💬 📢 ⚠️ 🚨 🆘 ✅ ❌ ❓ ❗ ⏰ ☕ 🍺 🍕 🍔 🔔"],
].map(([title, emoji]) => [title, emoji.split(" ")]);
// the strip above the composer shows the emoji used last, filled up with these until enough were used
const EMOJI_RECENT_COUNT = 8;
const EMOJI_DEFAULTS = ["👍", "❤️", "😂", "🙏", "👋", "✅", "🥾", "🔥"];
const REPLY_SNIPPET_CHARS = 120;
const PRECISION_BITS = [0, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 32];
const MAX_PUBLIC_PRECISION_BITS = 15;
// nodes without a device tracker are shown to ha-map as states under this prefix (they never reach Home Assistant)
// a position shared with less precision is drawn as a circle of its accuracy around the marker; beyond this radius
// the circle says little and would zoom the map out to the continent
const MAP_MAX_ACCURACY_M = 50000;
const MAP_ENTITY_PREFIX = "device_tracker.meshtastic_chat_node_";
// "1.3 dB · −103 dBm · 1 hop" for a received message; empty when the gateway reported nothing
const signalText = (m) => {
  const parts = [];
  if (isSet(m.snr)) parts.push(`${formatNumber(m.snr, 1)} dB`);
  if (isSet(m.rssi)) parts.push(`${formatNumber(m.rssi, 0)} dBm`);
  if (isSet(m.hops)) parts.push(m.hops === 0 ? "direct" : `${m.hops} hop${m.hops === 1 ? "" : "s"}`);
  return parts.join(" · ");
};
const signalTitle = (m) => {
  const parts = [];
  if (isSet(m.snr)) parts.push(`signal to noise ${formatNumber(m.snr, 1)} dB`);
  if (isSet(m.rssi)) parts.push(`signal strength ${formatNumber(m.rssi, 0)} dBm`);
  if (isSet(m.hops)) parts.push(m.hops === 0 ? "heard directly" : `relayed over ${m.hops} hop${m.hops === 1 ? "" : "s"}`);
  return parts.join(", ");
};

const precisionToMeters = (bits) => (bits && bits >= 2 ? Math.round(5976446 / 2 ** (bits - 2)) : null);
const precisionLabel = (bits) => {
  if (!bits) return "Off – no positions on this channel";
  if (bits >= 32) return "Full precision";
  return `About ${formatDistance(precisionToMeters(bits))}`;
};

// Minimal QR code encoder (byte mode, error correction level M, versions 1-20) used to show channel URLs.
// Returns a square array of booleans (true = dark module). Follows ISO 18004 / Nayuki's reference structure.

const QR_EC_CODEWORDS_PER_BLOCK_M = [0, 10, 16, 26, 18, 24, 16, 18, 22, 22, 26, 30, 22, 22, 24, 24, 28, 28, 26, 26, 26];
const QR_EC_BLOCKS_M = [0, 1, 1, 1, 2, 2, 4, 4, 4, 5, 5, 5, 8, 9, 9, 10, 10, 11, 13, 14, 16];
const QR_MAX_VERSION = 20;

const qrTotalCodewords = (version) => {
  let result = (16 * version + 128) * version + 64;
  if (version >= 2) {
    const align = Math.floor(version / 7) + 2;
    result -= (25 * align - 10) * align - 55;
    if (version >= 7) result -= 36;
  }
  return Math.floor(result / 8);
};

const qrDataCodewords = (version) =>
  qrTotalCodewords(version) - QR_EC_CODEWORDS_PER_BLOCK_M[version] * QR_EC_BLOCKS_M[version];

const qrAlignmentPositions = (version) => {
  if (version === 1) return [];
  const count = Math.floor(version / 7) + 2;
  const size = version * 4 + 17;
  const step = version === 32 ? 26 : Math.ceil((version * 4 + 4) / (count * 2 - 2)) * 2;
  const result = [6];
  for (let pos = size - 7; result.length < count; pos -= step) result.splice(1, 0, pos);
  return result;
};

const gfMultiply = (x, y) => {
  let z = 0;
  for (let i = 7; i >= 0; i--) {
    z = (z << 1) ^ ((z >>> 7) * 0x11d);
    z ^= ((y >>> i) & 1) * x;
  }
  return z & 0xff;
};

const reedSolomonRemainder = (data, degree) => {
  const divisor = new Array(degree).fill(0);
  divisor[degree - 1] = 1;
  let root = 1;
  for (let i = 0; i < degree; i++) {
    for (let j = 0; j < degree; j++) {
      divisor[j] = gfMultiply(divisor[j], root);
      if (j + 1 < degree) divisor[j] ^= divisor[j + 1];
    }
    root = gfMultiply(root, 0x02);
  }
  const result = new Array(degree).fill(0);
  for (const b of data) {
    const factor = b ^ result.shift();
    result.push(0);
    divisor.forEach((coef, i) => {
      result[i] ^= gfMultiply(coef, factor);
    });
  }
  return result;
};

const qrEncode = (text, { forceMask = -1 } = {}) => {
  const bytes = Array.from(new TextEncoder().encode(text));
  let version = 1;
  while (version <= QR_MAX_VERSION) {
    const countBits = version < 10 ? 8 : 16;
    if (4 + countBits + bytes.length * 8 <= qrDataCodewords(version) * 8) break;
    version++;
  }
  if (version > QR_MAX_VERSION) return null;

  // data bit stream: mode, count, bytes, terminator, padding
  const bits = [];
  const push = (value, length) => {
    for (let i = length - 1; i >= 0; i--) bits.push((value >>> i) & 1);
  };
  push(4, 4);
  push(bytes.length, version < 10 ? 8 : 16);
  for (const b of bytes) push(b, 8);
  const capacity = qrDataCodewords(version) * 8;
  push(0, Math.min(4, capacity - bits.length));
  while (bits.length % 8) bits.push(0);
  for (let pad = 0xec; bits.length < capacity; pad ^= 0xec ^ 0x11) push(pad, 8);
  const data = [];
  for (let i = 0; i < bits.length; i += 8) data.push(parseInt(bits.slice(i, i + 8).join(""), 2));

  // split into blocks, add error correction, interleave
  const blocks = QR_EC_BLOCKS_M[version];
  const ecLength = QR_EC_CODEWORDS_PER_BLOCK_M[version];
  const total = qrTotalCodewords(version);
  const shortBlocks = blocks - (total % blocks);
  const shortLength = Math.floor(total / blocks) - ecLength;
  const dataBlocks = [];
  const ecBlocks = [];
  for (let i = 0, offset = 0; i < blocks; i++) {
    const length = shortLength + (i < shortBlocks ? 0 : 1);
    const block = data.slice(offset, offset + length);
    offset += length;
    dataBlocks.push(block);
    ecBlocks.push(reedSolomonRemainder(block, ecLength));
  }
  const codewords = [];
  for (let i = 0; i <= shortLength; i++) {
    dataBlocks.forEach((block) => {
      if (i < block.length) codewords.push(block[i]);
    });
  }
  for (let i = 0; i < ecLength; i++) ecBlocks.forEach((block) => codewords.push(block[i]));

  // modules
  const size = version * 4 + 17;
  const modules = Array.from({ length: size }, () => new Array(size).fill(false));
  const reserved = Array.from({ length: size }, () => new Array(size).fill(false));
  const set = (x, y, dark) => {
    modules[y][x] = dark;
    reserved[y][x] = true;
  };
  const finder = (x, y) => {
    for (let dy = -4; dy <= 4; dy++) {
      for (let dx = -4; dx <= 4; dx++) {
        const xx = x + dx;
        const yy = y + dy;
        if (xx < 0 || yy < 0 || xx >= size || yy >= size) continue;
        const dist = Math.max(Math.abs(dx), Math.abs(dy));
        set(xx, yy, dist !== 2 && dist !== 4);
      }
    }
  };
  finder(3, 3);
  finder(size - 4, 3);
  finder(3, size - 4);
  for (let i = 0; i < size; i++) {
    if (!reserved[6][i]) set(i, 6, i % 2 === 0);
    if (!reserved[i][6]) set(6, i, i % 2 === 0);
  }
  const positions = qrAlignmentPositions(version);
  positions.forEach((cx, i) => {
    positions.forEach((cy, j) => {
      const corner = (i === 0 && j === 0) || (i === 0 && j === positions.length - 1) || (i === positions.length - 1 && j === 0);
      if (corner) return;
      for (let dy = -2; dy <= 2; dy++) {
        for (let dx = -2; dx <= 2; dx++) set(cx + dx, cy + dy, Math.max(Math.abs(dx), Math.abs(dy)) !== 1);
      }
    });
  });
  const drawFormat = (mask) => {
    let rem = (0 << 3) | mask; // level M = 00
    const value = rem;
    for (let i = 0; i < 10; i++) rem = (rem << 1) ^ ((rem >>> 9) * 0x537);
    const format = ((value << 10) | rem) ^ 0x5412;
    const bit = (i) => ((format >>> i) & 1) === 1;
    for (let i = 0; i <= 5; i++) set(8, i, bit(i));
    set(8, 7, bit(6));
    set(8, 8, bit(7));
    set(7, 8, bit(8));
    for (let i = 9; i < 15; i++) set(14 - i, 8, bit(i));
    for (let i = 0; i < 8; i++) set(size - 1 - i, 8, bit(i));
    for (let i = 8; i < 15; i++) set(8, size - 15 + i, bit(i));
    set(8, size - 8, true);
  };
  drawFormat(0);
  if (version >= 7) {
    let rem = version;
    for (let i = 0; i < 12; i++) rem = (rem << 1) ^ ((rem >>> 11) * 0x1f25);
    const info = (version << 12) | rem;
    for (let i = 0; i < 18; i++) {
      const dark = ((info >>> i) & 1) === 1;
      const a = size - 11 + (i % 3);
      const b = Math.floor(i / 3);
      set(a, b, dark);
      set(b, a, dark);
    }
  }

  // place codewords in the zigzag order
  let bitIndex = 0;
  for (let right = size - 1; right >= 1; right -= 2) {
    if (right === 6) right = 5;
    for (let vert = 0; vert < size; vert++) {
      for (let j = 0; j < 2; j++) {
        const x = right - j;
        const upward = ((right + 1) & 2) === 0;
        const y = upward ? size - 1 - vert : vert;
        if (reserved[y][x] || bitIndex >= codewords.length * 8) continue;
        modules[y][x] = ((codewords[bitIndex >>> 3] >>> (7 - (bitIndex & 7))) & 1) === 1;
        bitIndex++;
      }
    }
  }

  // masking: apply each mask, score it, keep the best
  const maskBit = (mask, x, y) => {
    switch (mask) {
      case 0: return (x + y) % 2 === 0;
      case 1: return y % 2 === 0;
      case 2: return x % 3 === 0;
      case 3: return (x + y) % 3 === 0;
      case 4: return (Math.floor(x / 3) + Math.floor(y / 2)) % 2 === 0;
      case 5: return ((x * y) % 2) + ((x * y) % 3) === 0;
      case 6: return (((x * y) % 2) + ((x * y) % 3)) % 2 === 0;
      default: return (((x + y) % 2) + ((x * y) % 3)) % 2 === 0;
    }
  };
  const applyMask = (mask) => {
    for (let y = 0; y < size; y++) {
      for (let x = 0; x < size; x++) if (!reserved[y][x] && maskBit(mask, x, y)) modules[y][x] = !modules[y][x];
    }
  };
  const penalty = () => {
    let result = 0;
    const runPenalty = (history) => {
      const n = history[1];
      if (n === 0 || history[2] !== n || history[3] !== n * 3 || history[4] !== n || history[5] !== n) return 0;
      return (history[0] >= n * 4 ? 1 : 0) + (history[6] >= n * 4 ? 1 : 0);
    };
    const line = (get) => {
      let runColor = false;
      let runLength = 0;
      const history = [0, 0, 0, 0, 0, 0, 0];
      const addRun = (len) => {
        if (!runColor) {
          history.pop();
          history.unshift(len);
          result += runPenalty(history) * 40;
        } else {
          history.pop();
          history.unshift(len);
        }
      };
      for (let i = 0; i < size; i++) {
        const c = get(i);
        if (c === runColor) {
          runLength++;
          if (runLength === 5) result += 3;
          else if (runLength > 5) result++;
        } else {
          addRun(runLength);
          runColor = c;
          runLength = 1;
        }
      }
      addRun(runLength);
      if (runColor) {
        history.pop();
        history.unshift(0);
        result += runPenalty(history) * 40;
      }
    };
    // the reference pads each line with light modules before checking finder-like patterns; emulate by a leading 0
    for (let y = 0; y < size; y++) line((x) => modules[y][x]);
    for (let x = 0; x < size; x++) line((y) => modules[y][x]);
    for (let y = 0; y < size - 1; y++) {
      for (let x = 0; x < size - 1; x++) {
        const c = modules[y][x];
        if (c === modules[y][x + 1] && c === modules[y + 1][x] && c === modules[y + 1][x + 1]) result += 3;
      }
    }
    let dark = 0;
    for (const row of modules) for (const m of row) if (m) dark++;
    const k = Math.ceil(Math.abs(dark * 20 - size * size * 10) / (size * size)) - 1;
    result += k * 10;
    return result;
  };
  let best = forceMask;
  if (best < 0) {
    let bestScore = Infinity;
    for (let mask = 0; mask < 8; mask++) {
      applyMask(mask);
      drawFormat(mask);
      const score = penalty();
      if (score < bestScore) {
        bestScore = score;
        best = mask;
      }
      applyMask(mask);
    }
  }
  applyMask(best);
  drawFormat(best);
  return modules;
};

const qrSvg = (text, { module = 4, margin = 4 } = {}) => {
  const modules = qrEncode(text);
  if (!modules) return "";
  const size = modules.length;
  const total = (size + margin * 2) * module;
  let path = "";
  modules.forEach((row, y) => {
    row.forEach((dark, x) => {
      if (dark) path += `M${(x + margin) * module} ${(y + margin) * module}h${module}v${module}h-${module}z`;
    });
  });
  return `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${total} ${total}" shape-rendering="crispEdges"><rect width="100%" height="100%" fill="#fff"/><path d="${path}" fill="#000"/></svg>`;
};

const escapeHtml = (value) =>
  String(value ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

// Home Assistant rejects a websocket call with { code, message }; fall back to what the error does carry rather
// than printing "[object Object]"
const errorText = (error) => {
  if (error && error.error) return errorText(error.error);
  if (error && typeof error.message === "string" && error.message) return error.message;
  if (error && typeof error === "object") return error.code ? `Error: ${error.code}` : JSON.stringify(error);
  return String(error);
};

const utf8Length = (text) => new TextEncoder().encode(text).length;

const isSet = (value) => value !== undefined && value !== null && value !== "";

// "LONG_FAST" -> "Long fast", "CLIENT_MUTE" -> "Client mute"
const prettyEnum = (value) => {
  const text = String(value ?? "").replace(/_/g, " ").toLowerCase();
  return text.charAt(0).toUpperCase() + text.slice(1);
};

// a value that is unknown here is a number, and a text in the form
const enumText = (value) => String(value ?? "");

const loraRegionOptions = ({ region, lora_choices: { regions } }) => {
  const current = regions.some(({ value }) => value === region)
    ? ""
    : `<option value="${escapeHtml(region ?? "")}" selected>${isSet(region) && region !== "UNSET" ? escapeHtml(region) : "Not set"}</option>`;
  const options = regions.map(
    ({ value, label }) => `<option value="${value}" ${value === region ? "selected" : ""}>${escapeHtml(label || value)}</option>`
  );
  return current + options.join("");
};

// `selected` is empty while the node uses a bandwidth and spreading factor of its own instead of a preset
const loraPresetOptions = (info, region, selected) => {
  const { regions, presets } = info.lora_choices;
  const [current, used] = [enumText(info.region), enumText(info.modem_preset)];
  const choice = regions.find(({ value }) => value === region);
  const allowed = [...(choice ? choice.presets : presets.map(({ value }) => value))];
  if (enumText(region) === current && selected === used && !allowed.includes(used)) allowed.unshift(used);
  const chosen = !selected || allowed.includes(selected) ? selected : choice?.default_preset;
  const label = (name) => presets.find(({ value }) => value === name)?.label || prettyEnum(name);
  const custom = selected ? "" : `<option value="" selected>Custom, set in the app</option>`;
  return custom + allowed.map((name) => `<option value="${escapeHtml(name)}" ${name === chosen ? "selected" : ""}>${escapeHtml(label(name))}</option>`).join("");
};

// the settings of the connected node that administrators can change, by the name of their command; `fields` is the form,
// `read` returns the changed values and a line about each for the confirmation, or an error
const GATEWAY_SETTINGS = {
  names: {
    label: "Names",
    icon: "mdi:rename-outline",
    hint: "The node announces its new name to the mesh and restarts.",
    fields: (node) => `
      <label>Long name
        <input name="long_name" value="${escapeHtml(node.long_name || "")}" maxlength="${node.gateway_info.long_name_max_bytes}">
      </label>
      <label>Short name
        <input name="short_name" value="${escapeHtml(node.short_name || "")}" maxlength="${node.gateway_info.short_name_max_bytes}">
      </label>`,
    read: (field, node) => {
      const values = {};
      const lines = [];
      for (const [name, label] of [["long_name", "long name"], ["short_name", "short name"]]) {
        const input = field(name);
        const value = input.value.trim();
        const limit = node.gateway_info[`${name}_max_bytes`];
        // a name left alone stays as it is, also one with spaces around it
        if (input.value === input.defaultValue || value === (node[name] || "")) continue;
        if (!value) return { error: `Enter a ${label}` };
        if (utf8Length(value) > limit) return { error: `The ${label} is limited to ${limit} bytes; accents and emoji take more than one` };
        values[name] = value;
        lines.push(`${label}: "${node[name] || ""}" → "${value}"`);
      }
      return { values, lines };
    },
  },
  role: {
    label: "Role",
    icon: "mdi:account-cog-outline",
    hint: "The node restarts to apply its role.",
    fields: ({ gateway_info: { role, roles } }) => `
      <label>Role
        <select name="role">${isSet(role) && !roles.some(({ value }) => value === role) ? `<option value="${escapeHtml(role)}" selected>${escapeHtml(prettyEnum(role))}</option>` : ""}${roles
          .map(({ value, role_label: label }) => `<option value="${value}" ${value === role ? "selected" : ""}>${escapeHtml(label || prettyEnum(value))}</option>`)
          .join("")}</select>
      </label>
      ${roles
        .filter((choice) => choice.role_description)
        .map(({ value, role_description: text }) => `<p class="hint" data-role="${value}" ${value === role ? "" : "hidden"}>${escapeHtml(text)}</p>`)
        .join("")}`,
    read: (field, { gateway_info: { role, roles } }) => {
      const { value } = field("role");
      if (value === String(role ?? "")) return { lines: [] }; // a role unknown here is a number
      const label = (name) => roles.find((choice) => choice.value === name)?.role_label || prettyEnum(name);
      return {
        values: { role: value },
        lines: [`role: ${isSet(role) ? `${label(role)} → ` : ""}${label(value)}`],
        warning: ["ROUTER", "ROUTER_LATE"].includes(value)
          ? "This role is for nodes in an exceptionally good position. Elsewhere it makes the mesh worse for everyone, see meshtastic.org/blog/choosing-the-right-device-role."
          : "",
      };
    },
  },
  lora: {
    label: "LoRa",
    icon: "mdi:radio-tower",
    hint: "The node may restart to apply a region or modem preset.",
    fields: ({ gateway_info: g }) => `
      <label>Region
        <select name="region">${loraRegionOptions(g)}</select>
      </label>
      <label>Modem preset
        <select name="modem_preset">${loraPresetOptions(g, g.region, g.use_preset ? enumText(g.modem_preset) : "")}</select>
      </label>
      <label>Hop limit
        <select name="hop_limit">${[0, 1, 2, 3, 4, 5, 6, 7]
          .map((hops) => `<option value="${hops}" ${hops === g.hop_limit ? "selected" : ""}>${hops}</option>`)
          .join("")}</select>
      </label>`,
    read: (field, { gateway_info: g }) => {
      const values = {};
      const lines = [];
      const text = (name) => field(name).selectedOptions[0]?.textContent;
      const region = field("region").value;
      const preset = field("modem_preset").value;
      const hops = Number(field("hop_limit").value);
      if (region !== enumText(g.region)) {
        values.region = region;
        lines.push(`region: ${text("region")}`);
      }
      if (preset && (preset !== enumText(g.modem_preset) || !g.use_preset)) {
        values.modem_preset = preset;
        lines.push(`modem preset: ${text("modem_preset")}`);
      }
      const isRadioChanged = lines.length > 0;
      if (hops !== g.hop_limit) {
        values.hop_limit = hops;
        lines.push(`hop limit: ${g.hop_limit} → ${hops}`);
      }
      return {
        values,
        lines,
        warning: isRadioChanged
          ? "The region must be the one you are in. The node only hears nodes with the same region and modem preset, and a frequency slot set in the app goes back to automatic."
          : "",
      };
    },
  },
};

// "HELTEC_V3" -> "Heltec V3", "T_ECHO" -> "T Echo", "RAK4631" stays
const prettyModel = (value) =>
  /^\d+$/.test(String(value ?? ""))
    ? `Unknown model (${value})`
    : String(value ?? "")
    .split("_")
    .filter(Boolean)
    .map((word) => (/^[A-Z]+$/.test(word) ? word[0] + word.slice(1).toLowerCase() : word))
    .join(" ");


// "batteryLevel" -> "Battery level"
const prettyKey = (key) => {
  const words = String(key).replace(/([a-z0-9])([A-Z])/g, "$1 $2").toLowerCase();
  return words.charAt(0).toUpperCase() + words.slice(1);
};

const formatNumber = (value, digits = 2) =>
  typeof value === "number" ? String(Math.round(value * 10 ** digits) / 10 ** digits) : String(value);

const formatDistance = (meters) => (meters < 1000 ? `${Math.round(meters)} m` : `${(meters / 1000).toFixed(meters < 10000 ? 1 : 0)} km`);

const compassPoint = (degrees) => COMPASS[Math.round((((degrees % 360) + 360) % 360) / 22.5) % 16];

const batteryText = (level) => (level > 100 ? "plugged in" : `${level} %`);

const formatDuration = (seconds) => {
  if (!isSet(seconds)) return "";
  const s = Math.max(0, Math.floor(seconds));
  const days = Math.floor(s / 86400);
  const hours = Math.floor((s % 86400) / 3600);
  const minutes = Math.floor((s % 3600) / 60);
  if (days) return `${days}d ${hours}h`;
  if (hours) return `${hours}h ${minutes}m`;
  return `${minutes}m`;
};

// labels and units for the telemetry values a node can answer with
const METRICS = {
  batteryLevel: ["Battery", batteryText],
  voltage: ["Voltage", (v) => `${formatNumber(v, 2)} V`],
  channelUtilization: ["Channel utilisation", (v) => `${formatNumber(v, 1)} %`],
  airUtilTx: ["Air utilisation (TX)", (v) => `${formatNumber(v, 1)} %`],
  uptimeSeconds: ["Uptime", (v) => formatDuration(v)],
  temperature: ["Temperature", (v) => `${formatNumber(v, 1)} °C`],
  relativeHumidity: ["Humidity", (v) => `${formatNumber(v, 0)} %`],
  barometricPressure: ["Pressure", (v) => `${formatNumber(v, 1)} hPa`],
  gasResistance: ["Gas resistance", (v) => `${formatNumber(v, 1)} MΩ`],
  iaq: ["Air quality index", (v) => formatNumber(v, 0)],
  lux: ["Light", (v) => `${formatNumber(v, 0)} lx`],
  windSpeed: ["Wind speed", (v) => `${formatNumber(v, 1)} m/s`],
  windDirection: ["Wind direction", (v) => `${formatNumber(v, 0)}°`],
  current: ["Current", (v) => `${formatNumber(v, 0)} mA`],
  distance: ["Distance", (v) => `${formatNumber(v, 0)} mm`],
  pm10Standard: ["PM1.0", (v) => `${formatNumber(v, 0)} µg/m³`],
  pm25Standard: ["PM2.5", (v) => `${formatNumber(v, 0)} µg/m³`],
  pm100Standard: ["PM10", (v) => `${formatNumber(v, 0)} µg/m³`],
  co2: ["CO₂", (v) => `${formatNumber(v, 0)} ppm`],
};
const formatMetric = (key, value) => {
  const known = METRICS[key];
  if (known) return [known[0], known[1](value)];
  const match = /^(ch\d)(Voltage|Current)$/.exec(key);
  if (match) return [`${match[1].toUpperCase()} ${match[2].toLowerCase()}`, `${formatNumber(value, 2)} ${match[2] === "Voltage" ? "V" : "mA"}`];
  return [prettyKey(key), formatNumber(value)];
};

const loadState = () => {
  try {
    return JSON.parse(window.localStorage.getItem(STORAGE_KEY)) || {};
  } catch (e) {
    return {};
  }
};

const saveState = (state) => {
  try {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(state));
  } catch (e) {
    // storage unavailable, the panel works without it
  }
};

// orders of the node list, used in the favourites and in the other nodes; nodes that lack the value go last
const lastHeard = (n) => n.last_heard || 0;
const hopsAway = (n) => n.hops_away ?? Number.MAX_SAFE_INTEGER;
const NODE_SORTS = {
  activity: { label: "Latest message", short: "Latest", compare: (a, b, lastTs) => lastTs(b) - lastTs(a) || lastHeard(b) - lastHeard(a) },
  heard: { label: "Recently heard", short: "Heard", compare: (a, b) => lastHeard(b) - lastHeard(a) },
  hops: { label: "Fewest hops", short: "Hops", compare: (a, b) => hopsAway(a) - hopsAway(b) || lastHeard(b) - lastHeard(a) },
  name: { label: "Name", short: "Name", compare: (a, b) => String(a.long_name).localeCompare(String(b.long_name)) },
};

// which nodes a section shows; ignored nodes only appear under their own choice, favourites among them included
const heardWithin = (seconds) => (n) => lastHeard(n) >= Date.now() / 1000 - seconds;
const NODE_FILTERS = {
  all: { label: "All nodes", short: "All", test: () => true },
  hour: { label: "Heard in the last hour", short: "Last hour", test: heardWithin(3600) },
  day: { label: "Heard in the last 24 hours", short: "Last 24 h", test: heardWithin(86400) },
  direct: { label: "Direct, no hops", short: "Direct", test: (n) => n.hops_away === 0 },
  messages: { label: "With messages", short: "Messages", test: (n, lastTs) => lastTs(n) > 0 },
  ignored: { label: "Ignored nodes", short: "Ignored", test: (n) => !!n.ignored, only: "others" },
};
// the two choices of a section: what it lists and in which order
const NODE_CHOICES = {
  filter: { title: "Show", icon: "mdi:filter-variant", options: NODE_FILTERS, initial: "all" },
  sort: { title: "Sort", icon: "mdi:sort", options: NODE_SORTS, initial: "activity" },
};

// avatars and map markers get one of 12 colours (hue-0 ... hue-11 in the style sheets), the same one for the same node
const HUE_COUNT = 12;
const avatarHue = (seed) => {
  let hash = 0;
  for (const c of String(seed)) hash = (hash * 31 + c.charCodeAt(0)) | 0;
  return Math.abs(hash) % HUE_COUNT;
};

// a node on the map: a round badge with the short name, drawn by Home Assistant's map element inside its own
// shadow root, so it brings its own style sheet
class MeshtasticChatMarker extends HTMLElement {
  constructor() {
    super();
    const root = this.attachShadow({ mode: "open" });
    root.innerHTML = "<slot></slot>";
    MARKER_STYLES.then((sheet) => {
      root.adoptedStyleSheets = [sheet];
    }).catch((err) => window.console.warn(`[Mesh Chat] marker styles: ${errorText(err)}`));
  }
}
customElements.define("meshtastic-chat-marker", MeshtasticChatMarker);

class MeshtasticChatPanel extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._gateways = [];
    this._entryId = null;
    this._conversation = null;
    this._messages = new Map(); // `${entryId}|${conversation}` -> message[]
    this._outdated = new Set(); // `${entryId}|${conversation}`, loaded again when opened
    this._partial = new Set(); // the same for those whose newest messages are up to date, but not all older ones
    this._subscription = null; // tells the live updates of this subscription from those of an earlier one
    this._arrived = null; // id -> subscription of the messages received while one is being sent
    this._shownError = null; // what the last _showError returned
    this._unconfirmed = new Map(); // `${entryId}|${conversation}` -> the message whose sending lost the connection
    this._reloads = new Map(); // `${entryId}|${conversation}` -> updates received during its latest reload
    this._filter = "";
    this._menu = null; // the open choices, as "section:kind"
    this._showThread = false;
    this._persisted = loadState();
    this._persisted.lastRead = this._persisted.lastRead || {};
    this._refreshTimer = null;
    this._retryTimer = null;
    this._loadsStarted = 0;
    this._loadShown = 0;
    this._linkChanges = new Map();
    this._entryReloads = new Map(); // entry_id -> until when the entry can be missing, as it is loaded again
    this._ignoring = new Set(); // `${entryId}|${num}` while the gateway confirms that it ignores the node, or no longer does
    this._messagesHtml = null;
    this._unsubscribe = null;
    this._initialized = false;
    this._loadError = null;
    this._onReady = null;
    this._details = null; // { kind: "node" | "channel", id, data, error, loading, busy, results }
    this._creating = new Map(); // entry_id -> the details of the new channel that the gateway is still creating
    this._failedChannels = new Map(); // entry_id -> the details of a new channel that failed, kept until it is created
    this._telemetryType = TELEMETRY_TYPES[0][0];
    this._mapCard = null;
    this._mapStates = null;
    this._mapView = null; // { data, focus, filter, element } while the full map is shown
    this._tooltipTimer = null;
    this._drafts = new Map(); // `${entryId}|${conversation}` -> { text, edit, channel, notice } that is not sent yet
    this._draftKey = null; // the conversation that the text box belongs to
    this._edits = 0;
    this._draftEdit = 0; // the number of the last edit of the text box, to tell a sent text from the same one typed again
    this._draftChannel = null; // the fingerprint of the channel that the text was written for
    this._draftNotice = ""; // why the text was removed, shown until another one is typed
    this._reply = null; // { entryId, conversation, id, name, text } while a message is being answered
  }

  set hass(hass) {
    const first = !this._hass;
    this._hass = hass;
    if (this._menuButton) this._menuButton.hass = hass;
    if (this._mapCard && "hass" in this._mapCard) this._mapCard.hass = this._mapHass(hass);
    if (this._mapView && this._mapView.element && "hass" in this._mapView.element) this._mapView.element.hass = hass;
    if (first) this._init();
  }

  get hass() {
    return this._hass;
  }

  set narrow(narrow) {
    this._narrow = narrow;
    if (this._menuButton) this._menuButton.narrow = narrow;
    this._applyLayout();
    if (this._initialized) this._markReadAtEnd();
  }

  set panel(panel) {
    this._panel = panel;
  }

  set route(route) {
    this._route = route;
  }

  connectedCallback() {
    if (this._hass && this._initialized && !this._unsubscribe) {
      this._subscribe();
      this._reload();
    }
    this._addReadyListener();
    this._startRefresh();
  }

  disconnectedCallback() {
    this._stopRefresh();
    this._removeReadyListener();
    this._hideTooltip();
    if (this._unsubscribe) {
      this._unsubscribe.then((unsub) => unsub()).catch(() => {});
      this._unsubscribe = null;
      this._subscription = null;
    }
  }

  // reload after the websocket reconnected; registered only while the element is in the document
  _addReadyListener() {
    if (this._onReady || !this._hass || !this._initialized) return;
    this._onReady = () => {
      this._outdateGatewayDetails(this._entryId); // an update can have been missed
      this._reload();
    };
    this._hass.connection.addEventListener("ready", this._onReady);
  }

  _removeReadyListener() {
    if (!this._onReady) return;
    const connection = this._hass && this._hass.connection;
    if (connection && typeof connection.removeEventListener === "function") {
      connection.removeEventListener("ready", this._onReady);
    }
    this._onReady = null;
  }

  // ---------- data ----------

  async _init() {
    const styles = await PANEL_STYLES.catch((err) => {
      window.console.warn(`[Mesh Chat] styles: ${errorText(err)}`);
      return null;
    });
    this._renderSkeleton(styles);
    this._initialized = true;
    await this._loadGateways();
    this._subscribe();
    this._startRefresh();
    if (this.isConnected) this._addReadyListener();
  }

  _startRefresh() {
    if (this._refreshTimer || !this._initialized) return;
    this._refreshTimer = window.setInterval(() => this._loadGateways(), TARGET_REFRESH_MS);
  }

  _stopRefresh() {
    if (this._refreshTimer) window.clearInterval(this._refreshTimer);
    this._refreshTimer = null;
    window.clearTimeout(this._retryTimer);
  }

  async _loadGateways({ keepOnError = false } = {}) {
    this._loadsStarted += 1;
    const load = this._loadsStarted;
    try {
      const gateways = await this._hass.callWS({ type: "meshtastic/chat/gateways" });
      if (load < this._loadShown) return;
      this._loadShown = load;
      for (const gateway of gateways) {
        gateway.available = gateway.connected ?? gateway.available;
        if (gateway.targets_loaded === false) {
          const loaded = this._gateways.find((g) => g.entry_id === gateway.entry_id);
          if (loaded) Object.assign(gateway, { channels: loaded.channels, nodes: loaded.nodes });
        } else if (load <= this._linkChanges.get(gateway.entry_id)) {
          gateway.targets_loaded = false;
        }
      }
      const isKept = this._keepReloadingGateways(gateways);
      this._followGatewayNumber(gateways);
      this._gateways = gateways;
      this._loadError = null;
      window.clearTimeout(this._retryTimer);
      if (this.isConnected && (isKept || gateways.some((g) => g.available && g.targets_loaded === false))) {
        this._retryTimer = window.setTimeout(() => this._loadGateways(), TARGET_RETRY_MS);
      }
    } catch (err) {
      if (load < this._loadShown) return;
      this._loadShown = load;
      this._loadError = errorText(err);
      if (keepOnError || this._detailsEl.querySelector("form.edit-form")) {
        for (const gateway of this._gateways) gateway.targets_loaded = false;
        window.clearTimeout(this._retryTimer);
        if (this.isConnected) this._retryTimer = window.setTimeout(() => this._loadGateways(), TARGET_RETRY_MS);
        this._render({ keepScroll: true });
        this._showError(this._loadError);
        return;
      }
      this._gateways = [];
    }

    const shown = `${this._entryId}|${this._conversation}`;
    if (!this._gateways.some((g) => g.entry_id === this._entryId)) {
      const remembered = this._persisted.entryId;
      const gateway = this._gateways.find((g) => g.entry_id === remembered) || this._gateways[0];
      this._entryId = gateway ? gateway.entry_id : null;
      this._conversation = null;
      this._closeDetails();
    }

    if (this._entryId && !this._conversation) {
      const gateway = this._gateway();
      const remembered = (this._persisted.conversation || {})[this._entryId];
      const known = remembered && this._conversationInfo(gateway, remembered);
      this._selectConversation(known ? remembered : this._defaultConversation(gateway), { showThread: false });
    }
    this._render({ keepScroll: shown === `${this._entryId}|${this._conversation}` });
    if (this._mapView) this._refreshFullMap();
    this._refreshOutdatedDetails();
  }

  _subscribe() {
    if (this._unsubscribe) return;
    const subscription = {};
    this._subscription = subscription;
    this._unsubscribe = this._hass.connection.subscribeMessage((update) => this._onUpdate(update, subscription), {
      type: "meshtastic/chat/subscribe",
    });
    this._unsubscribe.catch(() => {
      this._unsubscribe = null;
    });
  }

  _onUpdate(update, subscription) {
    const gateway = this._gateways.find((g) => g.entry_id === update.entry_id);
    if (update.kind === "gateway") {
      const atEnd = this._isAtEnd(8);
      this._linkChanges.set(update.entry_id, this._loadsStarted);
      if (gateway) Object.assign(gateway, { available: update.available, targets_loaded: false });
      this._outdateGatewayDetails(update.entry_id);
      this._renderList();
      this._updateComposer();
      if (atEnd) this._messagesEl.scrollTop = this._messagesEl.scrollHeight;
      if (update.available) this._loadGateways();
      return;
    }

    const key = `${update.entry_id}|${update.conversation}`;
    this._reloads.get(key)?.push(update);

    if (update.kind === "cleared") {
      // the history is known to be empty now; an empty list keeps the thread rendered instead of "Loading…"
      this._messages.set(key, []);
      this._outdated.delete(key);
      this._partial.delete(key);
      if (gateway) delete gateway.conversations[update.conversation];
      this._render({ keepScroll: true });
      return;
    }

    const message = update.message;
    if (update.kind === "message") this._arrived?.set(message.id, subscription);
    if (gateway && update.kind === "message") {
      const summary = gateway.conversations[update.conversation] || { count: 0 };
      gateway.conversations[update.conversation] = {
        ts: message.ts,
        text: message.text,
        direction: message.direction,
        from_short: message.from_short,
        count: Math.min(summary.count + 1, gateway.history_size ?? Infinity),
        // the gateway reports the latest incoming message still in stored
        // history, so trimming it out clears the unread dot without a reload
        last_in_ts: Object.hasOwn(update, "last_in_ts")
          ? update.last_in_ts
          : message.direction === "in"
            ? message.ts
            : summary.last_in_ts || null,
      };
      if (!this._conversationInfo(gateway, update.conversation)) {
        // message from a node the gateway did not know when the list was loaded
        this._loadGateways();
      }
    }
    const cached = this._messages.get(key);
    if (cached) {
      this._applyUpdate(cached, update);
      this._settleUnconfirmed(key);
      this._trimHistory(update.entry_id, update.conversation, cached);
    }

    const isOpen = update.entry_id === this._entryId && update.conversation === this._conversation;
    this._renderList();
    if (isOpen) this._renderMessages({ stickToBottom: update.kind === "message" && this._isAtEnd() });
  }

  _applyUpdate(messages, { kind, message }) {
    const index = messages.findIndex((m) => m.id === message.id);
    if (index >= 0) messages[index] = message;
    else if (kind === "message") messages.push(message);
  }

  // A message known only from the answer to sending it, because it was stored before the panel received live updates
  // again. Everything that arrived since is stored after it, whatever the clock of Home Assistant said meanwhile.
  _addSent(messages, { message, arrived }) {
    if (messages.some((m) => m.id === message.id)) return;
    const index = messages.findIndex((m) => arrived.has(m.id));
    messages.splice(index < 0 ? messages.length : index, 0, message);
  }

  // bring loaded messages up to date with the updates received since they were requested
  _applyUpdates(messages, updates) {
    // Home Assistant sends updates and answers in order: everything up to the last message that the loaded history holds
    // came before it was read, so a message missing from it was already trimmed or deleted
    const loaded = new Set(messages.map((m) => m.id));
    const last = updates.findLastIndex((u) => u.kind === "message" && loaded.has(u.message.id));
    const cleared = updates.findLastIndex((u) => u.kind === "cleared");
    updates.forEach((update, index) => {
      if (update.kind === "sent") {
        const isOlder = last > index || [...update.arrived].some((id) => loaded.has(id));
        if (index > cleared && !isOlder) this._addSent(messages, update);
      } else if (update.kind === "update" || index > last) {
        if (update.kind === "cleared") messages.length = 0;
        else this._applyUpdate(messages, update);
      }
    });
  }

  // Home Assistant drops the oldest messages of a full history. After the limit was lowered it keeps more until the next
  // message, which the summary tells.
  _trimHistory(entryId, conversation, messages) {
    const gateway = this._gateways.find((g) => g.entry_id === entryId);
    if (!gateway || !gateway.history_size) return;
    const kept = Math.max(gateway.history_size, gateway.conversations[conversation]?.count || 0);
    if (messages.length > kept) messages.splice(0, messages.length - kept);
  }

  // older messages are only added in front of the message they were requested for, and only the latest reload counts;
  // returns whether the messages were loaded
  async _loadHistory(entryId, conversation, before) {
    const key = `${entryId}|${conversation}`;
    const request = { type: "meshtastic/chat/history", entry_id: entryId, conversation, limit: HISTORY_LIMIT };
    const updates = [];
    if (before) request.before_id = before;
    else this._reloads.set(key, updates);
    const requestedFor = this._messages.get(key);
    // a reload replaces the list, live updates change it in place and can drop the message the page was requested for
    const isSuperseded = () => {
      if (!before) return this._reloads.get(key) !== updates;
      const shown = this._messages.get(key);
      return shown !== requestedFor || shown?.[0]?.id !== before;
    };
    try {
      let messages;
      let error = null;
      if (before) {
        const older = await this._hass.callWS(request);
        const shown = this._messages.get(key) || [];
        if (!shown.length || shown[0].id !== before) return false;
        messages = [...older, ...shown];
      } else {
        ({ messages, error } = await this._loadShownPages(key, request));
        if (isSuperseded()) return false;
        this._reloads.delete(key);
        this._applyUpdates(messages, updates);
        this._outdated.delete(key);
        if (error) this._partial.add(key);
        else this._partial.delete(key);
      }
      this._trimHistory(entryId, conversation, messages);
      this._messages.set(key, messages);
      this._settleUnconfirmed(key);
      if (error) this._showError(errorText(error));
      return true;
    } catch (err) {
      if (isSuperseded()) return false;
      if (!before) {
        this._reloads.delete(key);
        this._outdated.add(key);
        if (!this._messages.has(key)) this._messages.set(key, []);
      }
      this._showError(errorText(err));
      return false;
    }
  }

  _needsLoad(key) {
    return !this._messages.has(key) || this._outdated.has(key) || this._partial.has(key);
  }

  // The newest page, and the older ones back to the first message shown now. When an older page fails, the messages
  // shown now stand in for it if they reach up to the loaded ones; otherwise the older ones can be loaded again later.
  async _loadShownPages(key, request) {
    let page = await this._hass.callWS(request);
    let messages = page;
    const isShownEarlier = () => {
      const [shown] = this._messages.get(key) || [];
      return !!shown && !messages.some((m) => m.id === shown.id);
    };
    while (page.length === request.limit && isShownEarlier()) {
      try {
        page = await this._hass.callWS({ ...request, before_id: page[0].id });
      } catch (error) {
        const shown = this._messages.get(key) || [];
        const older = shown.slice(0, Math.max(0, shown.findIndex((m) => m.id === messages[0].id)));
        return { messages: [...older, ...messages], error };
      }
      messages = [...page, ...messages];
    }
    return { messages, error: null };
  }

  // reload the gateways and the open conversation; the others are loaded again when they are opened
  async _reload() {
    const gateways = this._loadGateways();
    const open = `${this._entryId}|${this._conversation}`;
    for (const key of this._messages.keys()) this._outdated.add(key);
    if (!this._entryId || !this._conversation) return;
    await this._loadHistory(this._entryId, this._conversation);
    this._renderList();
    this._renderMessages();
    await gateways;
    if (open !== `${this._entryId}|${this._conversation}`) return;
    this._markReadAtEnd();
    this._renderList();
  }

  // ---------- helpers ----------

  _gateway() {
    return this._gateways.find((g) => g.entry_id === this._entryId);
  }

  _gatewayNotice(gateway) {
    if (!gateway.available) return OFFLINE_TEXT;
    return gateway.targets_loaded === false ? TARGETS_LOADING_TEXT : "";
  }

  _isChannelGone(gateway) {
    if (!gateway || !this._conversation || this._isUnconfirmedChannel(gateway, this._conversation)) return false;
    return !this._conversationInfo(gateway, this._conversation);
  }

  _isUnconfirmedChannel(gateway, conversation) {
    return !!gateway && !!conversation && gateway.targets_loaded === false && conversation.startsWith("channel:");
  }

  _defaultConversation(gateway) {
    if (!gateway) return null;
    const primary = gateway.channels.find((c) => c.primary) || gateway.channels[0];
    return primary ? primary.conversation : null;
  }

  _conversationInfo(gateway, conversation) {
    if (!gateway || !conversation) return null;
    const channel = gateway.channels.find((c) => c.conversation === conversation);
    if (channel) return { kind: "channel", ...channel };
    const node = gateway.nodes.find((n) => n.conversation === conversation);
    if (node) return { kind: "node", ...node };
    if (conversation.startsWith("node:")) {
      const num = Number(conversation.slice(5));
      const userId = `!${num.toString(16).padStart(8, "0")}`;
      return { kind: "node", num, user_id: userId, long_name: userId, short_name: userId.slice(-4), conversation, stub: true };
    }
    return null;
  }

  _isUnread(gateway, conversation) {
    const summary = gateway.conversations[conversation];
    if (!summary) return false;
    const lastRead = (this._persisted.lastRead[gateway.entry_id] || {})[conversation] || 0;
    const loaded = this._messages.get(`${gateway.entry_id}|${conversation}`) || [];
    // the latest incoming message counts even when a reply is the newest summary
    // and this browser never loaded the history holding it
    if (summary.last_in_ts && summary.last_in_ts > lastRead) return true;
    return loaded.some((m) => m.direction === "in" && m.ts > lastRead);
  }

  _markReadAtEnd() {
    const gateway = this._gateway();
    if (!gateway || !this._isThreadVisible() || !this._isAtEnd(8) || !this._isUnread(gateway, this._conversation)) return;
    this._markRead();
    this._renderList();
  }

  // marks the open conversation as read up to the newest message shown
  _markRead() {
    const gateway = this._gateway();
    const key = `${this._entryId}|${this._conversation}`;
    const shown = this._messages.get(key) || [];
    if (!gateway || !shown.length || this._outdated.has(key)) return;
    const lastRead = (this._persisted.lastRead[gateway.entry_id] = this._persisted.lastRead[gateway.entry_id] || {});
    lastRead[this._conversation] = Math.max(...shown.map((m) => m.ts));
    saveState(this._persisted);
  }

  _isThreadVisible() {
    return this.isConnected && this._isThreadInLayout();
  }

  _isThreadInLayout() {
    return !this._mapView && (!this._narrow || (this._showThread && !this._details));
  }

  _language() {
    return (this._hass && this._hass.locale && this._hass.locale.language) || navigator.language;
  }

  _formatTime(ts) {
    return new Date(ts * 1000).toLocaleTimeString(this._language(), { hour: "2-digit", minute: "2-digit" });
  }

  _formatDateTime(ts) {
    if (!ts) return "";
    return new Date(ts * 1000).toLocaleString(this._language(), {
      day: "numeric",
      month: "short",
      hour: "2-digit",
      minute: "2-digit",
    });
  }

  _formatDay(ts) {
    const date = new Date(ts * 1000);
    const today = new Date();
    const yesterday = new Date();
    yesterday.setDate(today.getDate() - 1);
    if (date.toDateString() === today.toDateString()) return "Today";
    if (date.toDateString() === yesterday.toDateString()) return "Yesterday";
    return date.toLocaleDateString(this._language(), { weekday: "long", day: "numeric", month: "long" });
  }

  _formatDateTimeAgo(ts) {
    return `${this._formatDateTime(ts)} (${this._formatAgo(ts)} ago)`;
  }

  _formatAgo(ts) {
    if (!ts) return "";
    const seconds = Math.max(0, Date.now() / 1000 - ts);
    if (seconds < 60) return "now";
    if (seconds < 3600) return `${Math.floor(seconds / 60)}m`;
    if (seconds < 86400) return `${Math.floor(seconds / 3600)}h`;
    return `${Math.floor(seconds / 86400)}d`;
  }

  _avatar(seed, label, extraClass = "") {
    const hue = avatarHue(seed);
    return `<span class="avatar ${extraClass} hue-${hue}" aria-hidden="true">${escapeHtml(
      String(label || "?").slice(0, 4)
    )}</span>`;
  }

  _channelAvatar(channel) {
    return `<span class="avatar channel ${channel.public ? "public" : ""}" aria-hidden="true"><ha-icon icon="${
      channel.public ? "mdi:earth" : "mdi:lock"
    }"></ha-icon></span>`;
  }

  _star(node, { canFavorite, large = false } = {}) {
    if (!canFavorite && !node.favorite) return "";
    const label = node.favorite ? "Remove from favourites" : "Add to favourites";
    const interactive = canFavorite
      ? `data-action="favorite" data-node="${node.num}" role="button" tabindex="0" title="${escapeHtml(label)}"`
      : 'title="Favourite on the gateway"';
    return `<span class="star ${node.favorite ? "on" : ""} ${large ? "large" : ""}" ${interactive} aria-label="${escapeHtml(
      node.favorite ? "Favourite" : label
    )}"><ha-icon icon="${node.favorite ? "mdi:star" : "mdi:star-outline"}"></ha-icon></span>`;
  }

  // like the star: shown while pointing at the node, and always when it is on
  _ignoreMark(node, { canIgnore }) {
    if (!canIgnore && !node.ignored) return "";
    const label = node.ignored ? "Ignored – click to stop ignoring this node" : "Ignore this node";
    const interactive = canIgnore
      ? `data-action="ignore" data-node="${node.num}" data-ignored="${!node.ignored}" role="button" tabindex="0" title="${label}" aria-label="${label}"`
      : 'role="img" title="Ignored by the gateway" aria-label="Ignored"';
    return `<span class="ignore-mark ${node.ignored ? "on" : ""}" ${interactive}><ha-icon icon="mdi:cancel"></ha-icon></span>`;
  }

  _ignoreButton(node, { canIgnore, busy }) {
    if (!canIgnore || node.is_gateway) return "";
    const label = node.ignored ? "Stop ignoring this node" : "Ignore this node";
    return `<button class="icon-button ignore ${node.ignored ? "on" : ""}" data-action="ignore" data-node="${node.num}" data-ignored="${!node.ignored}" aria-pressed="${!!node.ignored}" aria-label="${label}" title="${label}" ${busy ? "disabled" : ""}>
      <ha-icon icon="mdi:cancel"></ha-icon>
    </button>`;
  }

  // navigate inside Home Assistant without a page reload
  _navigate(path) {
    window.history.pushState(null, "", path);
    window.dispatchEvent(new CustomEvent("location-changed", { detail: { replace: false } }));
  }

  _moreInfo(entityId) {
    this.dispatchEvent(new CustomEvent("hass-more-info", { detail: { entityId }, bubbles: true, composed: true }));
  }

  // ---------- actions ----------

  async _selectConversation(conversation, { showThread = true } = {}) {
    const changed = conversation !== this._conversation;
    if (changed) this._cancelReply();
    this._conversation = conversation;
    this._showThread = showThread;
    if (this._entryId && conversation) {
      this._persisted.entryId = this._entryId;
      this._persisted.conversation = this._persisted.conversation || {};
      this._persisted.conversation[this._entryId] = conversation;
      saveState(this._persisted);
    }
    if (changed && this._details) {
      // keep an open details pane in step with the conversation on wide screens, show the thread on phones
      if (this._narrow) this._closeDetails({ render: false });
      else this._openDetailsFor(conversation);
    }
    this._applyLayout();
    this._renderList();
    this._renderThread();
    if (!this._entryId || !conversation) return;

    const key = `${this._entryId}|${conversation}`;
    if (this._needsLoad(key)) {
      await this._loadHistory(this._entryId, conversation);
    }
    if (this._conversation === conversation) {
      if (this._isThreadVisible()) this._markRead();
      this._renderList();
      this._renderMessages({ stickToBottom: true });
      if (showThread && !this._narrow) this._textarea.focus();
    }
  }

  async _send() {
    const gateway = this._gateway();
    const conversation = this._conversation;
    const edit = this._draftEdit;
    const text = this._textarea.value.trim();
    if (!gateway || !conversation || !text || this._sending || this._isChannelGone(gateway)) return;
    if (this._composedLength(text) > gateway.max_bytes) return;

    const reply = this._reply && this._reply.entryId === gateway.entry_id && this._reply.conversation === conversation ? this._reply : null;
    this._sending = true;
    const key = `${gateway.entry_id}|${conversation}`;
    const before = this._messages.get(key);
    const sending = {
      key,
      edit,
      reply,
      text: this._composed(text),
      known: new Set((before || []).map((m) => m.id)),
      latest: gateway.conversations[conversation], // tells what was stored while the messages are not loaded
    };
    this._unconfirmed.delete(key);
    const received = new Map();
    this._arrived = received;
    this._updateComposer();
    try {
      const message = await this._hass.callWS({
        type: "meshtastic/chat/send",
        entry_id: gateway.entry_id,
        conversation,
        text,
        ...(this._draftChannel ? { fingerprint: this._draftChannel } : {}),
        ...(reply ? { reply_to: reply.id } : {}),
      });
      // the user may have moved on while the request was pending: the result belongs to the conversation it
      // was sent in. Normally the subscription delivers the message first, and what became of it since is known; this
      // covers a missing subscription.
      const cached = this._messages.get(key);
      const isMissed = !received.has(message.id);
      // a missed message was stored while the panel was not subscribed: after everything an earlier subscription
      // brought, and before everything this one did
      const arrived = new Set([...received.keys()].filter((id) => received.get(id) === this._subscription));
      const sent = { kind: "sent", message, arrived };
      if (isMissed) this._reloads.get(key)?.push(sent);
      const stillOpen = this._entryId === gateway.entry_id && this._conversation === conversation;
      if (cached && isMissed) {
        this._addSent(cached, sent);
        this._trimHistory(gateway.entry_id, conversation, cached);
      }
      if (cached && stillOpen) this._renderMessages({ stickToBottom: true });
      this._clearSent(sending);
    } catch (err) {
      const error = this._showError(errorText(err));
      if ((err?.error?.code ?? err?.code) === ERR_CONNECTION_LOST) {
        this._unconfirmed.set(key, { ...sending, error });
        this._settleUnconfirmed(key);
      }
      if (err && err.code === "channel_changed") this._loadGateways();
    } finally {
      this._sending = false;
      this._arrived = null;
      this._updateComposer();
      this._textarea.focus();
    }
  }

  // the text box keeps what was edited since
  _clearSent({ key, edit, reply }) {
    if (key === this._draftKey) {
      if (this._draftEdit === edit) this._setDraft("");
    } else if ((this._drafts.get(key) || {}).edit === edit) {
      this._drafts.delete(key);
    }
    if (this._reply === reply) this._cancelReply();
  }

  // Home Assistant can have sent a message although the connection was lost before it said so. Once the message shows up,
  // its text must not stay in the text box as if it still had to be sent.
  _settleUnconfirmed(key) {
    const lost = this._unconfirmed.get(key);
    const messages = this._messages.get(key);
    if (!lost || !messages) return;
    // older pages can bring the same text from before: only what is stored after the messages known then counts
    const { known, latest } = lost;
    const isKnown = (m) => (known.size ? known.has(m.id) : m.ts === latest?.ts && m.text === latest.text);
    const last = messages.findLastIndex(isKnown);
    if (last < 0 && !known.size && latest) return;
    const later = messages.slice(last + 1);
    // another user of Home Assistant can send the same text, and the same user can answer another message with it
    const user = this._hass.user?.name ?? null;
    const isSent = (m) =>
      m.direction === "out" &&
      m.text === lost.text &&
      (m.sent_by ?? null) === user &&
      (m.reply_preview?.id ?? null) === (lost.reply?.id ?? null);
    if (!later.some(isSent)) return;
    this._unconfirmed.delete(key);
    this._clearSent(lost);
    if (this._shownError === lost.error) lost.error.el.hidden = true; // an error of something else stays
    this._updateComposer();
  }

  // ---------- replies and emoji ----------

  _startReply(id) {
    const messages = this._messages.get(`${this._entryId}|${this._conversation}`) || [];
    const message = messages.find((m) => m.id === id);
    if (!message || !message.packet_id) return;
    this._reply = {
      entryId: this._entryId,
      conversation: this._conversation,
      id: message.id,
      name: message.direction === "out" ? "You" : message.from_name,
      text: message.text.slice(0, REPLY_SNIPPET_CHARS),
    };
    this._renderReplyBar();
    this._textarea.focus();
  }

  _cancelReply() {
    if (!this._reply) return;
    this._reply = null;
    this._renderReplyBar();
  }

  _renderReplyBar() {
    if (!this._replyEl) return;
    this._replyEl.hidden = !this._reply;
    if (!this._reply) return;
    this._replyEl.querySelector(".reply-bar-name").textContent = `Replying to ${this._reply.name}`;
    this._replyEl.querySelector(".reply-bar-snippet").textContent = this._reply.text;
  }

  // scroll to a quoted message and highlight it; nothing happens when it is not loaded (older than the page)
  _flashMessage(id) {
    const row = [...this._messagesEl.querySelectorAll("[data-message]")].find((el) => el.dataset.message === id);
    if (!row) return;
    row.scrollIntoView({ block: "center", behavior: "smooth" });
    row.classList.add("flash");
    window.setTimeout(() => row.classList.remove("flash"), 1500);
  }

  _emojiMarkup(emoji) {
    return `<button type="button" class="emoji" data-emoji="${emoji}" aria-label="${emoji}">${emoji}</button>`;
  }

  // the emoji used last (most recent first), padded with the defaults
  _recentEmoji() {
    const used = Array.isArray(this._persisted.recentEmoji) ? this._persisted.recentEmoji : [];
    return [...new Set([...used, ...EMOJI_DEFAULTS])].slice(0, EMOJI_RECENT_COUNT);
  }

  _rememberEmoji(emoji) {
    this._persisted.recentEmoji = [emoji, ...this._recentEmoji().filter((e) => e !== emoji)].slice(0, EMOJI_RECENT_COUNT);
    saveState(this._persisted);
  }

  _toggleEmojiPicker(open = this._emojiEl.hidden) {
    if (open) this._emojiRecentEl.innerHTML = this._recentEmoji().map((e) => this._emojiMarkup(e)).join("");
    else this._toggleAllEmoji(false);
    this._emojiEl.hidden = !open;
    this._emojiButton.setAttribute("aria-expanded", String(open));
  }

  _toggleAllEmoji(open = this._emojiAllEl.hidden) {
    this._emojiAllEl.hidden = !open;
    const expand = this._emojiEl.querySelector(".emoji-expand");
    expand.setAttribute("aria-expanded", String(open));
    expand.classList.toggle("open", open);
  }

  _insertEmoji(emoji) {
    const textarea = this._textarea;
    if (textarea.disabled) return;
    const start = textarea.selectionStart ?? textarea.value.length;
    const end = textarea.selectionEnd ?? start;
    textarea.setRangeText(emoji, start, end, "end");
    this._rememberEmoji(emoji);
    textarea.focus();
    this._onDraftEdited();
  }

  async _clearConversation() {
    const gateway = this._gateway();
    const info = this._conversationInfo(gateway, this._conversation);
    if (!gateway || !info || this._isUnconfirmedChannel(gateway, this._conversation)) return;
    const name = info.kind === "channel" ? info.name : info.long_name;
    // eslint-disable-next-line no-alert
    if (!window.confirm(`Delete the stored history of "${name}" in Home Assistant? Messages on devices are not affected.`)) {
      return;
    }
    try {
      await this._hass.callWS({ type: "meshtastic/chat/clear", entry_id: gateway.entry_id, conversation: this._conversation });
    } catch (err) {
      this._showError(errorText(err));
    }
  }

  async _loadOlder() {
    const key = `${this._entryId}|${this._conversation}`;
    const messages = this._messages.get(key) || [];
    if (!messages.length) return;
    if (!(await this._loadHistory(this._entryId, this._conversation, messages[0].id))) return;
    if (key !== `${this._entryId}|${this._conversation}`) return;
    this._renderMessages();
  }

  async _toggleFavorite(num) {
    const gateway = this._gateway();
    if (!gateway || !gateway.can_favorite) return;
    const node = gateway.nodes.find((n) => n.num === num);
    const details = this._details && this._details.kind === "node" && this._details.id === num ? this._details : null;
    const current = node ? node.favorite : details && details.data ? details.data.favorite : false;
    const favorite = !current;

    // optimistic: the gateway acknowledges within a few seconds, show the new state right away
    if (node) node.favorite = favorite;
    if (details && details.data) details.data.favorite = favorite;
    this._renderList();
    this._renderDetails();
    try {
      await this._hass.callWS({ type: "meshtastic/chat/favorite", entry_id: gateway.entry_id, node_id: num, favorite });
    } catch (err) {
      if (node) node.favorite = current;
      if (details && details.data) details.data.favorite = current;
      this._renderList();
      this._renderDetails();
      this._showError(`Could not ${favorite ? "add" : "remove"} the favourite: ${errorText(err)}`);
    }
  }

  // not shown before the gateway has confirmed it: the node must not look ignored while its messages still come in
  async _setIgnored(num, ignored) {
    const gateway = this._gateway();
    const key = gateway && `${gateway.entry_id}|${num}`;
    if (!gateway || !gateway.can_ignore || this._ignoring.has(key)) return;
    // the node in the list and in the open details, as they are now: both can be loaded again in the meantime
    const shown = () => {
      const listed = (this._gateways.find((g) => g.entry_id === gateway.entry_id)?.nodes || []).find((n) => n.num === num);
      const details = this._details;
      const isOpen = details && details.kind === "node" && details.id === num && details.entryId === gateway.entry_id;
      return [isOpen ? details.data : null, listed].filter(Boolean);
    };
    const [subject] = shown();
    if (!subject) return;
    const name = subject.long_name;
    const gatewayName = gateway.gateway.long_name || gateway.title;
    const prompt = ignored
      ? `Ignore "${name}" on ${gatewayName}?\n\nThe gateway drops everything it receives from this node, so its messages no longer arrive here or in any app connected to the gateway, and the gateway does not relay them. It also deletes what it knows about the node, such as its position and, depending on the firmware, its public key.\n\nMessages already stored in Home Assistant stay. The node disappears from the list; to see it again or stop ignoring it, choose “Ignored nodes” under Show.`
      : `Stop ignoring "${name}" on ${gatewayName}?\n\nMessages sent in the meantime are not recovered. Direct messages can fail until the gateway has heard the public key of the node again.`;
    // eslint-disable-next-line no-alert
    if (!window.confirm(prompt)) return;
    this._ignoring.add(key);
    this._renderDetails();
    let error = null;
    try {
      await this._hass.callWS({ type: "meshtastic/chat/ignore", entry_id: gateway.entry_id, node_id: num, ignored });
      for (const node of shown()) node.ignored = ignored;
    } catch (err) {
      error = `Could not ${ignored ? "ignore" : "stop ignoring"} ${name}: ${errorText(err)}`;
    }
    if (error) {
      this._ignoring.delete(key);
      this._render({ keepScroll: true });
      this._showError(error);
      return;
    }
    this._render({ keepScroll: true });
    // the gateway also deleted what it knew about the node, such as its position and maybe its key; the node can be
    // changed again once that is read, or an answer from before the next change would undo it here
    const details = this._details;
    const isOpen = details && details.kind === "node" && details.id === num && details.entryId === gateway.entry_id;
    const [node] = await Promise.all([
      isOpen ? this._hass.callWS({ type: "meshtastic/chat/node", entry_id: gateway.entry_id, node_id: num }).catch(() => null) : null,
      this._loadGateways({ keepOnError: true }),
    ]);
    this._ignoring.delete(key);
    if (node && this._details === details) details.data = node;
    this._renderDetails();
  }

  _openDetailsFor(conversation) {
    const info = this._conversationInfo(this._gateway(), conversation);
    if (!info) return;
    this._openDetails(info.kind, info.kind === "channel" ? info.index : info.num);
  }

  _openNewChannel() {
    const gateway = this._gateway();
    const free = (gateway && gateway.free_channel_indexes) || [];
    const pending = gateway && this._creating.get(gateway.entry_id);
    const failed = gateway && this._failedChannels.get(gateway.entry_id);
    if (!gateway || !gateway.can_manage_channels || !(pending || failed || free.length)) return;
    const open = this._details;
    const isOpen = open && open.kind === "new-channel" && open.entryId === gateway.entry_id;
    this._hideTooltip();
    const tried = isOpen && isSet(open.triedSlot) ? open : null;
    // the form of another channel must not pass its values on to this one
    if (!isOpen) this._detailsEl.querySelector("form.channel-form")?.remove();
    this._details = pending || tried || failed || {
      kind: "new-channel",
      id: isOpen && free.includes(open.id) ? open.id : free[0],
      entryId: gateway.entry_id,
      data: {},
      error: null,
      loading: false,
      busy: null,
      results: {},
    };
    this._detailsErrorEl = null;
    this._applyLayout();
    this._renderDetails();
    const name = this._detailsEl.querySelector("input[name=name]");
    if (name) name.focus();
  }

  // ---------- full map ----------

  _mapPoints(nodes) {
    return nodes.map((n) => ({
      num: n.num,
      short_name: n.short_name,
      long_name: n.long_name,
      latitude: n.position.latitude,
      longitude: n.position.longitude,
      accuracy: n.position.accuracy,
    }));
  }

  async _openFullMap(focus = null) {
    const gateway = this._gateway();
    if (!gateway) return;
    this._hideTooltip();
    const { thread, place } = this._mapView || {
      thread: `${this._entryId}|${this._conversation}`,
      place: this._readingPlace(),
    };
    if (this._narrow) this._closeDetails({ render: false });
    const view = { entryId: gateway.entry_id, data: null, error: null, focus, element: null, markers: new Map(), thread, place };
    this._mapView = view;
    this._applyLayout();
    this._renderFullMap();
    try {
      view.data = await this._hass.callWS({ type: "meshtastic/chat/map", entry_id: gateway.entry_id });
    } catch (err) {
      view.error = errorText(err);
    }
    if (this._mapView === view) this._renderFullMap();
  }

  _closeFullMap({ render = true } = {}) {
    if (!this._mapView) return;
    const { thread, place } = this._mapView;
    this._mapView = null;
    this._fullMapEl.hidden = true;
    this._fullMapEl.innerHTML = "";
    if (render) {
      this._applyLayout();
      this._renderThread({ keepScroll: thread === `${this._entryId}|${this._conversation}`, place });
    }
  }

  async _refreshFullMap() {
    const view = this._mapView;
    const gateway = this._gateway();
    if (!view || !gateway) return;
    try {
      const data = await this._hass.callWS({ type: "meshtastic/chat/map", entry_id: gateway.entry_id });
      if (this._mapView !== view) return;
      view.data = data;
      if (view.element && "editableLocations" in view.element) view.element.editableLocations = this._fullMapLocations(view);
    } catch (e) {
      // keep what is shown
    }
  }

  _fullMapLocations(view) {
    return this._mapLocations(this._mapPoints(view.data ? view.data.nodes : []), view.markers, view.focus);
  }

  // locations for Home Assistant's map element; markers are kept per node so they survive refreshes
  _mapLocations(points, markers = new Map(), focus = null) {
    const locations = [];
    for (const p of points) {
      let element = markers.get(p.num);
      if (!element) {
        element = this._mapMarkerElement(p);
        markers.set(p.num, element);
      }
      element.classList.toggle("focused", p.num === focus);
      locations.push({
        id: `node-${p.num}`,
        location: [p.latitude, p.longitude],
        title: p.long_name,
        element,
        elementSize: [36, 36],
        activatable: true,
        locationEditable: false,
        radiusEditable: false,
        fit: focus === null,
      });
      // The accuracy circle is a location of its own that does not take part in fitting the map: the map fits the
      // circles of the locations it fits, and one coarse circle (the gateway's, say) would zoom the whole map out
      // until the circles of the other nodes are hidden behind their markers.
      const radius = this._mapRadius(p);
      if (radius) {
        const key = `accuracy-${p.num}`;
        let center = markers.get(key);
        if (!center) {
          center = document.createElement("span"); // the circle needs a centre element; there is nothing to show
          markers.set(key, center);
        }
        locations.push({
          id: key,
          location: [p.latitude, p.longitude],
          radius,
          element: center,
          elementSize: [0, 0],
          activatable: false,
          locationEditable: false,
          radiusEditable: false,
          fit: false,
        });
      }
    }
    return locations;
  }

  // meters around the marker where the node's real position can be; none for exact or very coarse positions
  _mapRadius(point) {
    return point.accuracy > 0 && point.accuracy <= MAP_MAX_ACCURACY_M ? point.accuracy : null;
  }

  // a click on a node marker (the map fires it from inside its own shadow root)
  _onMapLocationClicked(ev) {
    const id = ev.detail && ev.detail.id;
    if (typeof id !== "string" || !id.startsWith("node-")) return;
    ev.stopPropagation();
    this._openDetails("node", Number(id.slice(5)));
  }

  _renderFullMap() {
    const el = this._fullMapEl;
    const view = this._mapView;
    if (!el) return;
    if (!view) {
      el.hidden = true;
      el.innerHTML = "";
      return;
    }
    el.hidden = false;
    el.innerHTML = `
      <div class="fullmap-canvas">${view.data ? "" : `<p class="empty center">${escapeHtml(view.error || "Loading…")}</p>`}</div>
      <button class="icon-button map-close" data-action="close-map" aria-label="Back to the chat" title="Back to the chat">
        <ha-icon icon="mdi:close"></ha-icon>
      </button>`;
    if (!view.data) return;
    this._mountFullMap(el.querySelector(".fullmap-canvas"), view);
  }

  async _mountFullMap(canvas, view) {
    const loaded = await this._loadMapElement(canvas);
    if (this._mapView !== view || !canvas.isConnected) return;
    if (!loaded) {
      canvas.innerHTML = `<p class="empty center">The map element could not be loaded in this frontend.</p>`;
      return;
    }
    const map = document.createElement("ha-map");
    if (!("editableLocations" in map)) {
      canvas.innerHTML = `<p class="empty center">This Home Assistant version is too old for the map view.</p>`;
      this._mapNote("the map element has no editableLocations in this frontend");
      return;
    }
    map.entities = [];
    map.editableLocations = this._fullMapLocations(view);
    map.autoFit = view.focus === null;
    map.themeMode = "auto";
    if ("hass" in map) map.hass = this._hass;
    canvas.replaceChildren(map);
    view.element = map;
    if (view.focus !== null) this._focusMapNode(view.focus);
  }

  _focusMapNode(num) {
    const view = this._mapView;
    if (!view || !view.data) return;
    const node = view.data.nodes.find((n) => n.num === num);
    if (!node) return;
    view.focus = num;
    if (view.element && "editableLocations" in view.element) {
      view.element.editableLocations = this._fullMapLocations(view);
      if (typeof view.element.setView === "function") view.element.setView([node.position.latitude, node.position.longitude], 15);
    }
  }

  // ---------- channel management ----------

  // raw field values of a channel form, to survive a re-render of the pane
  // The fields of a channel form are looked up with querySelector: Home Assistant's frontend patches the browser's
  // form field collection and its methods throw "Method not implemented" there.
  _formField(form, name) {
    return form.querySelector(`[name="${name}"]`);
  }

  _channelFormDraft(form) {
    const draft = { index: form.dataset.index, fields: {} };
    form.querySelectorAll("input[name], select[name]").forEach((element) => {
      draft.fields[element.name] = element.type === "checkbox" ? element.checked : element.value;
    });
    return draft;
  }

  // only what was edited: a field left alone follows the node, or saving would put its older value back
  _settingsFormDraft(form) {
    const { index, fields } = this._channelFormDraft(form);
    return { index, fields: Object.fromEntries(Object.entries(fields).filter(([name, value]) => value !== this._settingsAsRead[name])) };
  }

  _restoreChannelFormDraft(form, draft) {
    for (const [name, value] of Object.entries(draft.fields)) {
      const element = this._formField(form, name);
      if (!element) continue;
      if (element.type === "checkbox") element.checked = value;
      else if (element.options && ![...element.options].some((option) => option.value === value)) continue;
      else element.value = value;
    }
    const custom = this._formField(form, "custom_key");
    const key = this._formField(form, "key");
    if (custom && key) custom.hidden = key.value !== "custom";
  }

  // finds a field or a button again after the form was drawn anew
  _formSelector({ name, type, dataset }) {
    if (name) return `[name="${name}"]`;
    return dataset.action ? `[data-action="${dataset.action}"]` : `[type="${type}"]`;
  }

  _restoreFocus(form, typing) {
    const element = typing && form.querySelector(typing.selector);
    if (!element) return;
    element.focus({ preventScroll: true });
    if (isSet(typing.caret[0])) element.setSelectionRange(...typing.caret); // not on a select, a checkbox, a number or a button
  }

  _channelFormValues(form) {
    const values = {
      index: Number(form.dataset.index),
      name: this._formField(form, "name").value.trim(),
      key: this._formField(form, "key") ? this._formField(form, "key").value : "keep",
      uplink_enabled: this._formField(form, "uplink_enabled").checked,
      downlink_enabled: this._formField(form, "downlink_enabled").checked,
      position_precision: Number(this._formField(form, "position_precision").value),
    };
    if (values.key === "custom") values.key = this._formField(form, "custom_key").value.trim();
    if (this._formField(form, "index")) values.index = Number(this._formField(form, "index").value);
    return values;
  }

  _keyDescription(key) {
    const known = KEY_CHOICES.find(([value]) => value === key);
    return known ? known[1].charAt(0).toLowerCase() + known[1].slice(1) : "the entered key";
  }

  async _saveChannel(form) {
    const details = this._details;
    const gateway = this._gateway();
    if (!details || !gateway || details.busy) return;
    const values = this._channelFormValues(form);
    if (utf8Length(values.name) > gateway.channel_name_max_bytes) {
      this._showError(`Channel names are limited to ${gateway.channel_name_max_bytes} bytes`);
      return;
    }
    if (!values.key) {
      this._showError("Enter a key, or choose “No encryption”");
      return;
    }
    const creating = details.kind === "new-channel";
    if (creating && !this._formField(form, "index").value) {
      this._showError(this._gatewayNotice(gateway) || NO_SLOT_TEXT);
      return;
    }
    if (creating && this._triedSlotChannel(gateway, details)) return;
    const current = creating ? null : details.data;
    const message = { type: "meshtastic/chat/channel/set", entry_id: gateway.entry_id, index: values.index };
    const changes = [];
    if (creating) {
      message.role = "SECONDARY";
      message.name = values.name;
      message.key = values.key;
      message.uplink_enabled = values.uplink_enabled;
      message.downlink_enabled = values.downlink_enabled;
      message.position_precision = values.position_precision;
    } else {
      if (values.name !== (current.settings_name || "")) {
        message.name = values.name;
        changes.push(`name: "${current.settings_name || ""}" → "${values.name}"`);
      }
      if (values.key !== "keep") {
        message.key = values.key;
        changes.push(`key: ${this._keyDescription(values.key)} – devices with the old key will no longer read this channel`);
      }
      if (values.uplink_enabled !== !!current.uplink_enabled) {
        message.uplink_enabled = values.uplink_enabled;
        changes.push(`uplink to MQTT: ${values.uplink_enabled ? "on" : "off"}`);
      }
      if (values.downlink_enabled !== !!current.downlink_enabled) {
        message.downlink_enabled = values.downlink_enabled;
        changes.push(`downlink from MQTT: ${values.downlink_enabled ? "on" : "off"}`);
      }
      if (values.position_precision !== (current.position_precision_bits || 0)) {
        message.position_precision = values.position_precision;
        changes.push(`position sharing: ${precisionLabel(values.position_precision).toLowerCase()}`);
      }
      if (!changes.length) {
        this._showError("Nothing changed");
        return;
      }
    }
    const gatewayName = gateway.gateway.long_name || gateway.title;
    const prompt = creating
      ? `Create channel ${values.index} "${values.name}" on ${gatewayName} with ${this._keyDescription(values.key)}?\n\nThe gateway applies it immediately.`
      : `Save these changes to channel ${values.index} "${current.name}" on ${gatewayName}?\n\n${changes
          .map((c) => `• ${c}`)
          .join("\n")}\n\nThe gateway applies them immediately.`;
    // eslint-disable-next-line no-alert
    if (!window.confirm(prompt)) return;
    if (creating) {
      details.draft = this._channelFormDraft(form);
      this._creating.set(gateway.entry_id, details);
    }
    try {
      await this._applyChannel(message, details, creating ? "Creating…" : "Saving…");
    } finally {
      if (creating) {
        this._creating.delete(gateway.entry_id);
        this._renderList();
      }
    }
  }

  // the free slots, and the one this form tried to create a channel in
  _newChannelSlots(gateway, details) {
    const free = gateway.free_channel_indexes || [];
    return isSet(details.triedSlot) ? [...new Set([...free, details.triedSlot])].sort((a, b) => a - b) : free;
  }

  // choose another slot when the chosen one is gone; the form shown now moves along, so that its draft is kept
  _leaveMissingSlot(gateway, details) {
    const slots = this._newChannelSlots(gateway, details);
    if (details.busy || !slots.length || slots.includes(details.id)) return;
    const index = gateway.free_channel_indexes?.[0] ?? details.triedSlot;
    const form = this._detailsEl.querySelector("form.channel-form");
    if (form && form.dataset.index === String(details.id)) form.dataset.index = index;
    details.id = index;
  }

  // the channel in the slot this form tried to create one in, once the gateway lists it
  _triedSlotChannel(gateway, details) {
    if (!gateway || details.kind !== "new-channel" || details.id !== details.triedSlot) return null;
    return gateway.channels.find((channel) => channel.index === details.triedSlot) || null;
  }

  _triedSlotNotice(gateway, details) {
    if (details.busy || details.id !== details.triedSlot) return "";
    const channel = this._triedSlotChannel(gateway, details);
    if (channel) {
      const advice = (gateway.free_channel_indexes || []).length ? " If that is not the channel you want, choose another slot to create yours." : "";
      return `
        <div class="hint" role="status">Channel ${channel.index} now holds "${escapeHtml(channel.name)}".${advice}</div>
        <div class="actions">
          <button type="button" class="chip-button" data-action="open-channel" data-index="${channel.index}">
            <ha-icon icon="mdi:information-outline"></ha-icon>Show channel ${channel.index}
          </button>
        </div>`;
    }
    if (!details.isUnconfirmed) return "";
    return `<div class="hint" role="status">It is not known yet whether channel ${details.id} was created. You can try again in this slot: nothing is overwritten if it was.</div>`;
  }

  // whether a creation without an answer worked: the channel read from the slot has the settings that were sent. After
  // a rejection it is somebody else's channel, whatever its settings.
  _isCreatedAfterAll(details, channel) {
    if (!channel || !details || details.kind !== "new-channel" || !details.draft || !details.isUnconfirmed) return false;
    const { fields } = details.draft;
    const name = fields.name.trim();
    const bits = channel.position_precision_bits || 0;
    const wantedBits = Number(fields.position_precision);
    return (
      channel.index === details.triedSlot &&
      // the firmware stores the name "Default" as an empty one (Channels::fixupChannel)
      channel.settings_name === (name === "Default" ? "" : name) &&
      channel.uplink_enabled === fields.uplink_enabled &&
      channel.downlink_enabled === fields.downlink_enabled &&
      // since 2.8 it limits the precision of a public channel (MAX_POSITION_PRECISION_PUBLIC_KEY)
      (bits === wantedBits || (bits === MAX_PUBLIC_PRECISION_BITS && wantedBits > bits && this._isPublicKey(fields))) &&
      this._hasChosenKey(channel, fields)
    );
  }

  // the key that was sent, as a byte string; null for a random one, which the backend chooses, and for an unreadable one
  _chosenKey(fields) {
    if (fields.key !== "custom") return { default: "\x01", none: "" }[fields.key] ?? null;
    try {
      return atob(fields.custom_key.trim());
    } catch (e) {
      return null;
    }
  }

  // whether anyone has the key that was sent: none, a one-byte key, or the default key whatever its last byte
  // (Channels::usesPublicKey)
  _isPublicKey(fields) {
    const key = this._chosenKey(fields);
    if (key === null) return false;
    return key.length <= 1 || (key.length === DEFAULT_KEY.length && key.slice(0, -1) === DEFAULT_KEY.slice(0, -1));
  }

  _hasChosenKey(channel, fields) {
    const chosen = this._chosenKey(fields);
    // only the length is known of a random key
    if (chosen === null) return channel.key_bytes === RANDOM_KEY_BYTES[fields.key];
    // the firmware stores the full default key as its one-byte index (Channels::fixupChannel)
    const keys = [DEFAULT_KEY, "\x01"].includes(chosen) ? [DEFAULT_KEY, "\x01"] : [chosen];
    const key = keys.find(({ length }) => length === channel.key_bytes);
    if (!key) return key === "";
    try {
      const settings = atob(channel.settings_url.split("#")[1].replace(/-/g, "+").replace(/_/g, "/"));
      // the psk is field 2 of the ChannelSettings in the link, preceded by its length
      return settings.includes(`\x12${String.fromCharCode(key.length)}${key}`);
    } catch (e) {
      return false;
    }
  }

  // the draft of a new channel is kept until the channel in its slot is read and turns out to be the one it was sent for
  async _showChannel(index) {
    const tried = this._details;
    const opened = this._openDetails("channel", index);
    const shown = this._details;
    await opened;
    if (this._details !== shown || !this._isCreatedAfterAll(tried, shown?.data)) return;
    this._failedChannels.delete(tried.entryId);
    this._renderList();
  }

  async _disableChannel() {
    const details = this._details;
    const gateway = this._gateway();
    if (!details || details.kind !== "channel" || !gateway || details.busy) return;
    const name = details.data ? details.data.name : `Channel ${details.id}`;
    // eslint-disable-next-line no-alert
    if (
      !window.confirm(
        `Disable channel ${details.id} "${name}" on ${gateway.gateway.long_name || gateway.title}?\n\nThe gateway stops sending and receiving on it. The stored history stays and the channel can be created again later.`
      )
    ) {
      return;
    }
    await this._applyChannel(
      { type: "meshtastic/chat/channel/set", entry_id: gateway.entry_id, index: details.id, role: "DISABLED" },
      details,
      "Disabling…"
    );
  }

  async _applyChannel(message, details, busyLabel) {
    const gateway = this._gateway();
    if (gateway && this._gatewayNotice(gateway)) {
      this._showError(this._gatewayNotice(gateway));
      return;
    }
    details.busy = busyLabel;
    if (details.kind === "new-channel" && details.triedSlot !== message.index) {
      details.triedSlot = message.index;
      details.isUnconfirmed = false;
    }
    this._renderDetails();
    let result;
    try {
      // the slot can hold another channel by now; the gateway only applies the change to the one shown here
      result = await this._hass.callWS({ ...message, expected_url: details.data.settings_url ?? null });
    } catch (err) {
      if (details.kind === "new-channel") {
        if (err?.code === "invalid_format") {
          details.isUnconfirmed = false;
          await this._loadGateways({ keepOnError: true });
        } else if (!["not_found", "unauthorized"].includes(err?.code)) {
          details.isUnconfirmed = true;
        }
      }
      details.busy = null; // only now, so a retry cannot succeed before this failure is noted
      const isShown = this._details === details;
      if (details.kind === "new-channel") this._failedChannels.set(details.entryId, details);
      if (isShown) this._renderDetails();
      if (!isShown || !this._triedSlotChannel(this._gateway(), details)) this._showError(errorText(err));
      return;
    }
    if (details.kind === "new-channel") {
      delete details.draft;
      this._failedChannels.delete(details.entryId);
    }
    await this._loadGateways();
    details.busy = null;
    if (this._details !== details) return;
    if (result.role === "DISABLED") {
      this._closeDetails({ render: false });
      if (this._conversation === result.conversation) this._selectConversation(this._defaultConversation(this._gateway()), { showThread: false });
      this._render({ keepScroll: true });
      if (this._loadError) this._showError(this._loadError);
      return;
    }
    // show the stored channel; a new channel also becomes the open conversation
    this._details = { ...details, kind: "channel", id: result.index, data: result, error: null, loading: false };
    this._detailsEl.querySelector("form.channel-form")?.remove();
    const isOpen = this._conversation === result.conversation;
    if (!isOpen) {
      this._conversation = result.conversation;
      this._showThread = !this._narrow;
      this._persisted.conversation = this._persisted.conversation || {};
      this._persisted.conversation[this._entryId] = result.conversation;
      saveState(this._persisted);
      const key = `${this._entryId}|${result.conversation}`;
      if (this._needsLoad(key)) {
        this._loadHistory(this._entryId, result.conversation).then(() => {
          if (key === `${this._entryId}|${this._conversation}`) this._renderMessages({ stickToBottom: true });
        });
      }
    }
    this._applyLayout();
    this._render({ keepScroll: isOpen });
    if (this._loadError) this._showError(this._loadError);
  }

  async _copyText(text) {
    try {
      await navigator.clipboard.writeText(text);
      this._showError("Link copied");
    } catch (e) {
      this._showError("Could not copy – select the link and copy it by hand");
    }
  }

  async _openDetails(kind, id) {
    const gateway = this._gateway();
    if (!gateway) return;
    this._hideTooltip();
    const previous = this._details;
    const details = { kind, id, entryId: gateway.entry_id, data: null, error: null, loading: true, busy: null, results: {}, reads: 0, outdated: false };
    if (previous && previous.kind === kind && previous.id === id && previous.entryId === gateway.entry_id) {
      // reopening the same node keeps the results of earlier requests
      details.results = previous.results;
    }
    this._details = details;
    this._detailsErrorEl = null;
    this._applyLayout();
    this._renderDetails();
    this._renderList();
    try {
      await this._readDetails(details);
    } catch (err) {
      details.error = errorText(err);
    }
    details.loading = false;
    if (this._details !== details) return;
    this._renderDetails();
    this._refreshOutdatedDetails();
  }

  _closeDetails({ render = true } = {}) {
    if (!this._details) return;
    this._details = null;
    this._detailsErrorEl = null;
    this._unmountMap();
    if (render) {
      this._applyLayout();
      this._renderDetails();
      this._renderList();
      this._markReadAtEnd();
    }
  }

  async _nodeRequest(request) {
    const details = this._details;
    const gateway = this._gateway();
    if (!details || details.kind !== "node" || !gateway || details.busy) return;
    details.busy = request;
    this._renderDetails();
    const message = {
      type: "meshtastic/chat/node/request",
      entry_id: gateway.entry_id,
      node_id: details.id,
      request,
    };
    if (request === "telemetry") message.telemetry_type = this._telemetryType;
    try {
      const response = await this._hass.callWS(message);
      details.results[request] = { ok: true, ts: Date.now() / 1000, result: response.result, type: message.telemetry_type };
      if (response.node) details.data = response.node;
    } catch (err) {
      window.console.warn("[Mesh Chat] request failed", request, err);
      details.results[request] = { ok: false, ts: Date.now() / 1000, error: errorText(err), type: message.telemetry_type };
    }
    details.busy = null;
    if (this._details === details) this._renderDetails();
  }

  // the text as it is sent
  _composed(text) {
    const gateway = this._gateway();
    const prefix = gateway && gateway.prefix ? `${gateway.prefix}: ` : "";
    return prefix + text;
  }

  _composedLength(text) {
    return utf8Length(this._composed(text));
  }

  _showError(message) {
    if (this._shownError) this._shownError.el.hidden = true;
    // one for each call, so an error can be told from a later one with the same text
    const error = { el: this._errorTarget() };
    this._shownError = error;
    error.el.textContent = message;
    error.el.hidden = false;
    window.clearTimeout(this._errorTimer);
    this._errorTimer = window.setTimeout(() => {
      error.el.hidden = true;
    }, 8000);
    return error;
  }

  // the error line of a pane that is visible now, or once the panel is shown again
  _errorTarget() {
    if (this._details && this._detailsErrorEl) return this._detailsErrorEl;
    if (this._isThreadInLayout()) return this._errorEl;
    // without the conversation there is the list, except on phones while the map is open
    return this._narrow && this._mapView ? this._mapErrorEl : this._listErrorEl;
  }

  // The pane with the error can be hidden before the time of the error is up. Details that are rendered again drop their
  // own error, but not one that was moved there. When nobody did anything, as after a reconnect, they keep both.
  _moveError({ keepError = false } = {}) {
    const error = this._shownError;
    if (!error || error.el.hidden) return;
    const isInPanel = this.shadowRoot.contains(error.el); // not when its details were drawn again
    if (!isInPanel && !error.isMoved && !keepError) return;
    const target = this._errorTarget();
    if (target === error.el) return;
    target.textContent = error.el.textContent;
    target.hidden = false;
    if (isInPanel) error.isMoved = true; // it comes from another pane
    error.el.hidden = true;
    error.el = target;
  }

  // keep the text box of each conversation apart, so a message can't end up in another one
  _showDraft(info) {
    const key = `${this._entryId}|${this._conversation}`;
    if (key !== this._draftKey) {
      if (this._draftKey) {
        const left = { text: this._textarea.value, edit: this._draftEdit, channel: this._draftChannel, notice: this._draftNotice };
        this._drafts.set(this._draftKey, left);
      }
      const draft = this._drafts.get(key);
      this._draftKey = key;
      this._draftNotice = draft ? draft.notice : "";
      this._draftChannel = draft ? draft.channel : null;
      this._draftEdit = draft ? draft.edit : 0;
      this._setDraft(draft ? draft.text : "");
    }
    const channel = info && info.fingerprint;
    if (!channel || this._gateway().targets_loaded === false) return;
    if (this._draftChannel && this._draftChannel !== channel && this._textarea.value) {
      this._setDraft("");
      this._draftEdit = ++this._edits;
      this._draftNotice = "Another channel is in this slot now, or its name or key changed. The unsent text was removed.";
    }
    this._draftChannel = channel;
  }

  _onDraftEdited() {
    this._draftEdit = ++this._edits;
    this._autoGrow();
    this._updateComposer();
  }

  _setDraft(text) {
    this._textarea.value = text;
    this._autoGrow();
  }

  _autoGrow() {
    const textarea = this._textarea;
    textarea.style.height = "auto";
    // a hidden text box has no height; it is measured again when it is shown
    if (textarea.scrollHeight) textarea.style.height = `${Math.min(textarea.scrollHeight, 160)}px`;
  }

  // ---------- tooltip ----------

  _scheduleTooltip(item) {
    if (!window.matchMedia || !window.matchMedia("(hover: hover)").matches) return;
    this._hideTooltip();
    this._tooltipTimer = window.setTimeout(() => this._showTooltip(item), TOOLTIP_DELAY_MS);
  }

  _showTooltip(item) {
    const gateway = this._gateway();
    const node = gateway && gateway.nodes.find((n) => n.num === Number(item.dataset.node));
    if (!node || !this._tooltipEl || !item.isConnected) return;

    const rows = [];
    if (isSet(node.hw_model)) rows.push(["Hardware", prettyModel(node.hw_model)]);
    if (isSet(node.role)) rows.push(["Role", prettyEnum(node.role)]);
    if (node.last_heard) rows.push(["Heard", `${this._formatAgo(node.last_heard)} ago${node.via_mqtt ? " via MQTT" : ""}`]);
    if (isSet(node.hops_away)) rows.push(["Hops", String(node.hops_away)]);
    if (isSet(node.snr)) rows.push(["SNR", `${formatNumber(node.snr, 1)} dB`]);
    if (isSet(node.battery_level)) rows.push(["Battery", batteryText(node.battery_level)]);
    const flags = [];
    if (node.favorite) flags.push("favourite");
    if (node.ignored) flags.push("ignored");
    if (node.has_public_key) flags.push("public key");
    if (node.has_position) flags.push("position");
    if (flags.length) rows.push(["Flags", flags.join(", ")]);

    this._tooltipEl.innerHTML = `
      <div class="name">${escapeHtml(node.long_name)}</div>
      <div class="sub">${escapeHtml(node.short_name)} · ${escapeHtml(node.user_id)}</div>
      <dl>${rows.map(([k, v]) => `<dt>${escapeHtml(k)}</dt><dd>${escapeHtml(v)}</dd>`).join("")}</dl>
      <div class="hint">Click to chat, open the header for details</div>
    `;
    const tooltip = this._tooltipEl;
    tooltip.hidden = false;
    const rect = item.getBoundingClientRect();
    const width = tooltip.offsetWidth;
    const height = tooltip.offsetHeight;
    let left = rect.right + 8;
    let top = rect.top;
    if (left + width > window.innerWidth - 8) {
      left = Math.max(8, rect.left + 16);
      top = rect.bottom + 4;
    }
    if (top + height > window.innerHeight - 8) top = Math.max(8, window.innerHeight - height - 8);
    tooltip.style.left = `${left}px`;
    tooltip.style.top = `${top}px`;
  }

  _hideTooltip() {
    window.clearTimeout(this._tooltipTimer);
    this._tooltipTimer = null;
    if (this._tooltipEl) this._tooltipEl.hidden = true;
  }

  // ---------- map ----------

  _unmountMap() {
    this._mapCard = null;
    this._mapStates = null;
  }

  // Home Assistant's map element (ha-map) is loaded on demand by its map card. Creating a map card loads it;
  // afterwards the element is used directly and draws a marker per node. Recent frontends take the markers through
  // the element's "editableLocations" property (it also fires a click event per location); older ones, which still
  // take a "hass" property, get a copy of hass with a synthetic state per node instead.
  _mapHass(hass) {
    if (!this._mapStates || !hass) return hass;
    return { ...hass, states: { ...hass.states, ...this._mapStates } };
  }

  _mapMarkerElement(point) {
    const element = document.createElement("meshtastic-chat-marker");
    element.title = point.long_name;
    element.textContent = String(point.short_name || "?").slice(0, 4);
    element.classList.add(`hue-${avatarHue(point.num)}`);
    return element;
  }

  // Make the frontend load ha-map: a dashboard's card helpers do it when a dashboard was opened before, otherwise
  // a hui-card (available on every page of recent frontends) creating a map card does. Resolves to true when the
  // element is defined.
  async _loadMapElement(container) {
    if (customElements.get("ha-map")) return true;
    const config = { type: "map", geo_location_sources: ["meshtastic"] }; // a valid map card that shows nothing
    let probe = null;
    try {
      // the probe card is attached to the document: the frontend loads lazy cards (and with them ha-map) only
      // for connected elements
      if (customElements.get("hui-card")) {
        probe = document.createElement("hui-card");
        probe.hass = this._hass;
        probe.config = config;
        if (typeof probe.load === "function") probe.load();
      } else if (typeof window.loadCardHelpers === "function") {
        const helpers = await window.loadCardHelpers();
        probe = helpers.createCardElement(config);
        probe.hass = this._hass;
      } else {
        this._mapNote("no way to load the map element in this frontend");
        return false;
      }
      probe.classList.add("map-probe");
      container.appendChild(probe);
      await Promise.race([customElements.whenDefined("ha-map"), new Promise((resolve) => window.setTimeout(resolve, 10000))]);
    } catch (e) {
      this._mapNote(`loading the map element failed: ${errorText(e)}`);
    } finally {
      if (probe) probe.remove();
    }
    if (!customElements.get("ha-map")) {
      this._mapNote("the map element did not load within 10 s");
      return false;
    }
    return true;
  }

  // Why the map is missing, shown under the details map and logged so problems can be reported precisely
  _mapNote(text, root = this._detailsEl) {
    window.console.warn(`[Mesh Chat] map: ${text}`);
    const status = root && root.querySelector(".map-status");
    if (status) {
      status.textContent = `Map (panel ${PANEL_BUILD}): ${text}`;
      status.hidden = false;
    }
  }

  // states and entities for the older "hass" interface of the map element: one synthetic tracker per node
  _syntheticMapStates(points) {
    const states = {};
    const entities = [];
    const now = new Date().toISOString();
    for (const p of points) {
      const entityId = `${MAP_ENTITY_PREFIX}${p.num}`;
      states[entityId] = {
        entity_id: entityId,
        state: String(p.short_name || "?").slice(0, 4),
        last_changed: now,
        last_updated: now,
        context: { id: entityId, parent_id: null, user_id: null },
        attributes: {
          friendly_name: p.long_name,
          latitude: p.latitude,
          longitude: p.longitude,
          source_type: "gps",
          gps_accuracy: this._mapRadius(p) || 0,
          icon: "mdi:radio-tower",
        },
      };
      entities.push({
        entity_id: entityId,
        name: p.long_name,
        label_mode: "state",
        color: `hsl(${avatarHue(p.num) * (360 / HUE_COUNT)}, 45%, 45%)`,
      });
    }
    return { states, entities };
  }

  async _mountMap(container, points, details) {
    this._mapCard = null;
    this._mapStates = null;
    if (!points.length) return;
    try {
      if (!(await this._loadMapElement(container))) return;
      const map = document.createElement("ha-map");
      if ("editableLocations" in map) {
        map.entities = [];
        map.editableLocations = this._mapLocations(points);
        if ("hass" in map) map.hass = this._hass;
      } else if ("hass" in map) {
        const { states, entities } = this._syntheticMapStates(points);
        this._mapStates = states;
        map.entities = entities;
        map.hass = this._mapHass(this._hass);
      } else {
        this._mapNote("the map element has neither editableLocations nor hass; nodes cannot be drawn");
        return;
      }
      map.autoFit = true;
      map.themeMode = "auto";
      if (this._details !== details || !container.isConnected) {
        this._mapStates = null;
        return;
      }
      container.replaceChildren(map);
      this._mapCard = map;
    } catch (e) {
      this._mapNote(`failed: ${errorText(e)}`);
    }
  }

  // ---------- rendering ----------

  _renderSkeleton(styles) {
    if (styles) this.shadowRoot.adoptedStyleSheets = [styles];
    this.shadowRoot.innerHTML = `
      <div class="toolbar">
        <ha-menu-button></ha-menu-button>
        <div class="title">Mesh Chat</div>
        <select class="gateway-select" aria-label="Gateway" hidden></select>
        <button class="icon-button toolbar-button" data-action="map" aria-label="Map of the mesh" title="Map of the mesh">
          <ha-icon icon="mdi:map-marker-multiple-outline"></ha-icon>
        </button>
      </div>
      <div class="layout">
        <aside class="sidebar">
          <div class="search">
            <ha-icon icon="mdi:magnify"></ha-icon>
            <input type="search" placeholder="Search channels and nodes" aria-label="Search channels and nodes" />
          </div>
          <nav class="conversations" aria-label="Conversations"></nav>
          <div class="error" role="alert" hidden></div>
        </aside>
        <main class="thread">
          <header class="thread-header"></header>
          <div class="messages" role="log" aria-live="polite"></div>
          <div class="error" role="alert" hidden></div>
          <p class="offline" role="status" hidden></p>
          <p class="draft-notice" role="status" hidden></p>
          <div class="reply-bar" hidden>
            <ha-icon icon="mdi:reply"></ha-icon>
            <div class="reply-bar-text"><span class="reply-bar-name"></span><span class="reply-bar-snippet"></span></div>
            <button type="button" class="icon-button" data-action="cancel-reply" aria-label="Cancel reply" title="Cancel reply">
              <ha-icon icon="mdi:close"></ha-icon>
            </button>
          </div>
          <div class="emoji-picker" role="group" aria-label="Emoji" hidden>
            <div class="emoji-all" hidden>${EMOJI_GROUPS.map(
              ([title, emoji]) =>
                `<div class="emoji-group" role="group" aria-label="${escapeHtml(title)}"><h3>${escapeHtml(title)}</h3>${emoji
                  .map((e) => this._emojiMarkup(e))
                  .join("")}</div>`
            ).join("")}</div>
            <div class="emoji-bar">
              <div class="emoji-recent"></div>
              <button type="button" class="emoji-expand" data-action="emoji-expand" aria-expanded="false" aria-label="Show all emoji" title="All emoji">
                <ha-icon icon="mdi:chevron-up"></ha-icon>
              </button>
            </div>
          </div>
          <form class="composer">
            <div class="composer-field">
              <button type="button" class="emoji-toggle" data-action="emoji" aria-label="Emoji" aria-expanded="false" title="Emoji">
                <ha-icon icon="mdi:emoticon-happy-outline"></ha-icon>
              </button>
              <textarea rows="1" aria-label="Message"></textarea>
              <span class="counter"></span>
            </div>
            <button type="submit" class="send" aria-label="Send">
              <ha-icon icon="mdi:send"></ha-icon>
            </button>
          </form>
        </main>
        <section class="fullmap" aria-label="Map of the mesh" hidden></section>
        <aside class="details" aria-label="Details" hidden></aside>
        <div class="error map-error" role="alert" hidden></div>
      </div>
      <div class="tooltip" role="tooltip" hidden></div>
    `;

    const root = this.shadowRoot;
    this._menuButton = root.querySelector("ha-menu-button");
    this._menuButton.hass = this._hass;
    this._menuButton.narrow = this._narrow;
    this._gatewaySelect = root.querySelector(".gateway-select");
    this._layoutEl = root.querySelector(".layout");
    this._listEl = root.querySelector(".conversations");
    this._headerEl = root.querySelector(".thread-header");
    this._messagesEl = root.querySelector(".messages");
    this._errorEl = root.querySelector(".thread .error");
    this._listErrorEl = root.querySelector(".sidebar .error");
    this._mapErrorEl = root.querySelector(".map-error");
    this._detailsEl = root.querySelector(".details");
    this._fullMapEl = root.querySelector(".fullmap");
    this._detailsErrorEl = null;
    this._tooltipEl = root.querySelector(".tooltip");
    this._offlineEl = root.querySelector(".offline");
    this._draftNoticeEl = root.querySelector(".draft-notice");
    this._replyEl = root.querySelector(".reply-bar");
    this._emojiEl = root.querySelector(".emoji-picker");
    this._emojiAllEl = root.querySelector(".emoji-all");
    this._emojiRecentEl = root.querySelector(".emoji-recent");
    this._emojiButton = root.querySelector(".emoji-toggle");
    this._form = root.querySelector(".composer");
    this._textarea = root.querySelector("textarea");
    this._counter = root.querySelector(".counter");
    this._sendButton = root.querySelector(".send");
    const search = root.querySelector("input[type=search]");

    search.addEventListener("input", () => {
      this._filter = search.value.trim().toLowerCase();
      this._renderList();
    });

    // a click anywhere else, or Escape, closes the open choices
    root.addEventListener("click", (ev) => {
      if (this._menu && !ev.target.closest(".node-menu, [data-action=node-menu]")) this._setMenu(null);
    });
    root.addEventListener("keydown", (ev) => {
      if (this._menu && ev.key === "Escape") this._setMenu(null, this._menu);
    });

    root.querySelector(".toolbar-button").addEventListener("click", () => {
      if (this._mapView) this._closeFullMap();
      else this._openFullMap();
    });

    this._fullMapEl.addEventListener("click", (ev) => {
      const action = ev.target.closest("[data-action]");
      if (!action) return;
      const { dataset } = action;
      if (dataset.action === "close-map") this._closeFullMap();
    });
    this._fullMapEl.addEventListener("editable-location-clicked", (ev) => this._onMapLocationClicked(ev));

    this._gatewaySelect.addEventListener("change", () => {
      this._entryId = this._gatewaySelect.value;
      this._conversation = null;
      this._closeDetails({ render: false });
      this._closeFullMap({ render: false });
      const gateway = this._gateway();
      const remembered = (this._persisted.conversation || {})[this._entryId];
      this._selectConversation(
        remembered && this._conversationInfo(gateway, remembered) ? remembered : this._defaultConversation(gateway),
        { showThread: false }
      );
    });

    const activate = (ev) => {
      if (ev.target.closest("[data-action=new-channel]")) {
        ev.preventDefault();
        this._openNewChannel();
        return;
      }
      if (ev.target.closest("[data-action=gateway-details]")) {
        ev.preventDefault();
        const gateway = this._gateway();
        if (gateway && gateway.gateway.num !== null && gateway.gateway.num !== undefined) this._openDetails("node", gateway.gateway.num);
        return;
      }
      const menuButton = ev.target.closest("[data-action=node-menu]");
      if (menuButton) {
        ev.preventDefault();
        const { menu } = menuButton.dataset;
        this._setMenu(this._menu === menu ? null : menu, menu);
        return;
      }
      const choice = ev.target.closest("[data-action=node-choice]");
      if (choice) {
        ev.preventDefault();
        ev.stopPropagation();
        const { section, kind, value } = choice.dataset;
        const saved = (this._persisted.nodeChoices = this._persisted.nodeChoices || {});
        saved[`${section}:${kind}`] = value;
        saveState(this._persisted);
        this._setMenu(null, `${section}:${kind}`);
        return;
      }
      const star = ev.target.closest("[data-action=favorite]");
      if (star) {
        ev.preventDefault();
        ev.stopPropagation();
        this._toggleFavorite(Number(star.dataset.node));
        return;
      }
      const ignore = ev.target.closest("[data-action=ignore]");
      if (ignore) {
        ev.preventDefault();
        ev.stopPropagation();
        this._setIgnored(Number(ignore.dataset.node), ignore.dataset.ignored === "true");
        return;
      }
      const item = ev.target.closest("[data-conversation]");
      if (item) {
        ev.preventDefault();
        this._selectConversation(item.dataset.conversation);
      }
    };
    this._listEl.addEventListener("click", activate);
    this._listEl.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter" || ev.key === " ") activate(ev);
      else this._moveInMenu(ev);
    });
    this._listEl.addEventListener("mouseover", (ev) => {
      const item = ev.target.closest("[data-node]");
      if (item && !item.contains(ev.relatedTarget)) this._scheduleTooltip(item);
    });
    this._listEl.addEventListener("mouseout", (ev) => {
      const item = ev.target.closest("[data-node]");
      if (item && !item.contains(ev.relatedTarget)) this._hideTooltip();
    });
    this._listEl.addEventListener("scroll", () => this._hideTooltip(), { passive: true });
    this._listEl.addEventListener("mousedown", () => this._hideTooltip());

    this._headerEl.addEventListener("click", (ev) => {
      const action = ev.target.closest("[data-action]");
      if (!action) return;
      if (action.dataset.action === "back") {
        this._showThread = false;
        this._applyLayout();
      } else if (action.dataset.action === "clear") {
        this._clearConversation();
      } else if (action.dataset.action === "details") {
        if (this._details) this._closeDetails();
        else this._openDetailsFor(this._conversation);
      }
    });

    this._detailsEl.addEventListener("click", (ev) => {
      const action = ev.target.closest("[data-action]");
      if (!action) return;
      const { dataset } = action;
      if (dataset.action === "close-details") this._closeDetails();
      else if (dataset.action === "favorite") this._toggleFavorite(Number(dataset.node));
      else if (dataset.action === "ignore") this._setIgnored(Number(dataset.node), dataset.ignored === "true");
      else if (dataset.action === "request") this._nodeRequest(dataset.request);
      else if (dataset.action === "navigate") this._navigate(dataset.href);
      else if (dataset.action === "more-info") this._moreInfo(dataset.entity);
      else if (dataset.action === "open-conversation") this._selectConversation(dataset.conversation);
      else if (dataset.action === "open-node") this._openDetails("node", Number(dataset.node));
      else if (dataset.action === "open-channel") this._showChannel(Number(dataset.index));
      else if (dataset.action === "open-map") this._openFullMap(Number(dataset.node));
      else if (dataset.action === "copy") this._copyText(dataset.text);
      else if (dataset.action === "disable-channel") this._disableChannel();
      else if (dataset.action === "edit-settings") this._editSettings(dataset.settings);
    });
    this._detailsEl.addEventListener("editable-location-clicked", (ev) => this._onMapLocationClicked(ev));
    this._detailsEl.addEventListener("hass-more-info", (ev) => {
      const entityId = ev.detail && ev.detail.entityId;
      if (!entityId || !entityId.startsWith(MAP_ENTITY_PREFIX)) return;
      ev.stopPropagation();
      ev.preventDefault();
      this._openDetails("node", Number(entityId.slice(MAP_ENTITY_PREFIX.length)));
    });
    this._detailsEl.addEventListener("submit", (ev) => {
      const form = ev.target.closest("form.edit-form");
      if (!form) return;
      ev.preventDefault();
      if (form.matches(".settings-form")) this._saveSettings(form);
      else this._saveChannel(form);
    });
    this._detailsEl.addEventListener("keydown", (ev) => {
      if ((ev.key === "Enter" || ev.key === " ") && ev.target.closest("[data-action=favorite]")) {
        ev.preventDefault();
        this._toggleFavorite(Number(ev.target.closest("[data-action=favorite]").dataset.node));
      }
    });
    this._detailsEl.addEventListener("change", (ev) => {
      if (ev.target.matches("select.telemetry-type")) this._telemetryType = ev.target.value;
      if (ev.target.matches("select[name=role]")) this._showRoleHint(ev.target.form);
      if (ev.target.matches("select[name=region]")) this._limitPresets(ev.target.form);
      if (ev.target.matches("select[name=key]")) {
        const custom = this._formField(ev.target.form, "custom_key");
        custom.hidden = ev.target.value !== "custom";
        if (!custom.hidden) custom.focus();
      }
      if (ev.target.matches("select[name=index]") && this._details) {
        this._details.id = Number(ev.target.value);
        ev.target.form.dataset.index = ev.target.value;
        if (isSet(this._details.triedSlot)) {
          this._renderDetails();
          this._detailsEl.querySelector("select[name=index]")?.focus();
        }
      }
    });

    this._messagesEl.addEventListener("click", (ev) => {
      if (ev.target.closest("[data-action=older]")) this._loadOlder();
      const author = ev.target.closest("[data-action=dm]");
      if (author && author.dataset.conversation !== this._conversation) this._selectConversation(author.dataset.conversation);
      const reply = ev.target.closest("[data-action=reply]");
      if (reply) this._startReply(reply.dataset.id);
      const quote = ev.target.closest("[data-action=goto]");
      if (quote) this._flashMessage(quote.dataset.id);
    });

    this._messagesEl.addEventListener("scroll", () => this._markReadAtEnd());

    this._messagesEl.addEventListener("keydown", (ev) => {
      const quote = ev.target.closest("[data-action=goto]");
      if (quote && (ev.key === "Enter" || ev.key === " ")) {
        ev.preventDefault();
        this._flashMessage(quote.dataset.id);
      }
    });

    this._replyEl.addEventListener("click", (ev) => {
      if (ev.target.closest("[data-action=cancel-reply]")) this._cancelReply();
    });

    this._emojiButton.addEventListener("click", () => this._toggleEmojiPicker());
    // keep the focus (and the cursor) in the message while an emoji is picked
    this._emojiEl.addEventListener("mousedown", (ev) => ev.preventDefault());
    this._emojiEl.addEventListener("click", (ev) => {
      const emoji = ev.target.closest("[data-emoji]");
      if (emoji) this._insertEmoji(emoji.dataset.emoji);
      if (ev.target.closest("[data-action=emoji-expand]")) this._toggleAllEmoji();
    });

    this._form.addEventListener("submit", (ev) => {
      ev.preventDefault();
      this._send();
    });

    this._textarea.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter" && !ev.shiftKey && !ev.isComposing) {
        ev.preventDefault();
        this._send();
      } else if (ev.key === "Escape") {
        // first the picker, then the reply
        if (!this._emojiEl.hidden) this._toggleEmojiPicker(false);
        else this._cancelReply();
      }
    });

    this._textarea.addEventListener("input", () => this._onDraftEdited());
  }

  _applyLayout() {
    if (!this._layoutEl) return;
    this._layoutEl.classList.toggle("narrow", !!this._narrow);
    this._layoutEl.classList.toggle("show-thread", !!this._showThread);
    this._layoutEl.classList.toggle("show-details", !!this._details);
    this._layoutEl.classList.toggle("show-map", !!this._mapView);
    this._moveError();
    this._autoGrow();
  }

  _render({ keepScroll = false } = {}) {
    if (!this._layoutEl) return;
    this._renderGatewaySelect();
    this._renderList();
    this._renderThread({ keepScroll });
    this._renderDetails({ keepError: true });
  }

  _renderGatewaySelect() {
    const select = this._gatewaySelect;
    select.hidden = this._gateways.length < 2;
    select.innerHTML = this._gateways
      .map(
        (g) =>
          `<option value="${escapeHtml(g.entry_id)}" ${g.entry_id === this._entryId ? "selected" : ""}>${escapeHtml(
            g.gateway.long_name || g.title
          )}</option>`
      )
      .join("");
  }

  _nodeChoice(section, kind) {
    const value = (this._persisted.nodeChoices || {})[`${section}:${kind}`];
    return Object.hasOwn(NODE_CHOICES[kind].options, value) ? value : NODE_CHOICES[kind].initial;
  }

  _setMenu(menu, focus = null) {
    this._menu = menu;
    this._menuOpening = menu !== null; // only a menu that has just been opened animates, not one that is redrawn
    this._renderList();
    this._menuOpening = false;
    // an opened menu takes the focus on its current choice, a closed one gives it back to its button
    if (menu) this._listEl.querySelector(".node-menu [aria-checked=true]")?.focus();
    else if (focus) this._listEl.querySelector(`[data-action=node-menu][data-menu="${focus}"]`)?.focus();
  }

  // opens upwards when the list has no room below the button
  _placeMenu() {
    const menu = this._listEl.querySelector(".node-menu");
    if (!menu) return;
    const list = this._listEl.getBoundingClientRect();
    const button = menu.previousElementSibling.getBoundingClientRect();
    const height = menu.offsetHeight + 4;
    menu.classList.toggle("up", button.bottom + height > list.bottom && button.top - height >= list.top);
  }

  // up and down move through the choices of an open menu
  _moveInMenu(ev) {
    const menu = ev.target.closest(".node-menu");
    if (!menu || (ev.key !== "ArrowDown" && ev.key !== "ArrowUp")) return;
    ev.preventDefault();
    const choices = [...menu.querySelectorAll("button")];
    const step = ev.key === "ArrowDown" ? 1 : -1;
    choices[(choices.indexOf(ev.target) + step + choices.length) % choices.length].focus();
  }

  // a section heading with its count, and below it what the section shows and in which order
  _nodeHeading(section, title, shown, total) {
    const controls = Object.entries(NODE_CHOICES)
      .map(([kind, { title: what, icon, options, initial }]) => {
        const menu = `${section}:${kind}`;
        const current = this._nodeChoice(section, kind);
        const open = this._menu === menu;
        const choices = Object.entries(options)
          .filter(([, { only }]) => !only || only === section)
          .map(
            ([value, option]) =>
              `<button role="menuitemradio" aria-checked="${value === current}" data-action="node-choice" data-section="${section}" data-kind="${kind}" data-value="${value}">${option.label}${value === current ? `<ha-icon icon="mdi:check"></ha-icon>` : ""}</button>`
          )
          .join("");
        const narrowed = kind === "filter" && current !== initial;
        return `<span class="node-control">
          <button class="node-toggle ${narrowed ? "narrowed" : ""}" data-action="node-menu" data-menu="${menu}" aria-haspopup="menu" aria-expanded="${open}" aria-label="${what} ${title}: ${options[current].label}"><ha-icon icon="${icon}"></ha-icon>${what}: ${options[current].short}</button>
          ${open ? `<div class="node-menu ${this._menuOpening ? "opening" : ""}" role="menu">${choices}</div>` : ""}
        </span>`;
      })
      .join("");
    return `<h2>${title} · ${shown === total ? total : `${shown} of ${total}`}</h2><div class="node-controls">${controls}</div>`;
  }

  _renderList() {
    if (!this._listEl) return;
    this._hideTooltip();
    const gateway = this._gateway();
    if (!gateway) {
      this._listEl.innerHTML = this._loadError
        ? `<p class="empty">${escapeHtml(this._loadError)}</p>`
        : `<p class="empty">No gateway has Mesh Chat enabled. Turn it on in the Meshtastic integration options.</p>`;
      return;
    }

    const filter = this._filter;
    const matches = (...values) => !filter || values.some((v) => String(v || "").toLowerCase().includes(filter));

    const channelItems = gateway.channels
      .filter((c) => matches(c.name, `#${c.name}`))
      .map((c) => this._listItem(gateway, c.conversation, {
        avatar: this._channelAvatar(c),
        title: c.name,
        badge: c.public ? "public" : "",
      }))
      .join("");

    const lastTs = (n) => (gateway.conversations[n.conversation] || {}).ts || 0;
    const nodes = gateway.nodes.filter((n) => matches(n.long_name, n.short_name, n.user_id));
    // conversations with nodes that are no longer in the node database
    const knownNodes = new Set(gateway.nodes.map((n) => n.conversation));
    const orphaned = Object.keys(gateway.conversations)
      .filter((c) => c.startsWith("node:") && !knownNodes.has(c))
      .map((c) => this._conversationInfo(gateway, c))
      .filter((n) => matches(n.long_name, n.user_id));

    // a mark that is set comes first, so that no gap is left for a hidden star
    const marks = (n) => {
      const star = this._star(n, { canFavorite: gateway.can_favorite });
      const ignore = this._ignoreMark(n, { canIgnore: gateway.can_ignore });
      return n.ignored ? ignore + star : star + ignore;
    };
    const nodeItem = (n) =>
      this._listItem(gateway, n.conversation, {
        avatar: this._avatar(n.num, n.short_name),
        title: n.long_name,
        trailing: n.stub ? "" : marks(n),
        meta: n.last_heard ? `heard ${this._formatAgo(n.last_heard)} ago` : "",
        node: n.stub ? null : n.num,
      });
    const arranged = (section, list) => {
      const { test } = NODE_FILTERS[this._nodeChoice(section, "filter")];
      const { compare } = NODE_SORTS[this._nodeChoice(section, "sort")];
      return list.filter((n) => test(n, lastTs)).sort((a, b) => compare(a, b, lastTs));
    };
    const ignored = nodes.filter((n) => n.ignored);
    const allFavourites = nodes.filter((n) => n.favorite && !n.ignored);
    const notIgnored = [...nodes.filter((n) => !n.favorite && !n.ignored), ...orphaned];
    const allOthers = this._nodeChoice("others", "filter") === "ignored" ? ignored : notIgnored;
    const favourites = arranged("favourites", [...allFavourites]);
    const others = arranged("others", [...allOthers]);
    const nothing = (all) => `<p class="empty">${all.length ? "No nodes match this filter" : "No matching nodes"}</p>`;
    const noOthers = allOthers === ignored && !filter ? '<p class="empty">No ignored nodes</p>' : nothing(allOthers);
    // a section that the filter empties keeps its heading, so that the filter can be taken off again
    const favouriteSection = allFavourites.length
      ? this._nodeHeading("favourites", "Favourites", favourites.length, allFavourites.length) +
        (favourites.map(nodeItem).join("") || nothing(allFavourites))
      : "";
    const otherSection =
      allOthers.length || !allFavourites.length || ignored.length || allOthers === ignored
        ? this._nodeHeading("others", "Direct messages", others.length, allOthers.length) +
          (others.map(nodeItem).join("") || noOthers)
        : "";

    const notice = this._gatewayNotice(gateway);
    const unavailable = notice ? `<p class="empty warning">${notice}</p>` : "";

    const isStarted = this._creating.has(gateway.entry_id) || this._failedChannels.has(gateway.entry_id);
    const hasSlot = isStarted || (gateway.free_channel_indexes || []).length > 0;
    const canCreate = gateway.can_manage_channels && !notice && hasSlot;
    const own = gateway.gateway || {};
    const gatewayOpen = this._details && this._details.kind === "node" && this._details.id === own.num;
    const gatewayRow =
      own.num !== null && own.num !== undefined
        ? `<div class="item gateway-row ${gatewayOpen ? "selected" : ""}" role="button" tabindex="0" data-action="gateway-details" title="Details of your gateway">
             ${this._avatar(own.num, own.short_name)}
             <span class="item-text">
               <span class="item-title"><span class="name">${escapeHtml(own.long_name || gateway.title)}</span></span>
               <span class="preview">Your gateway · ${escapeHtml(own.user_id || "")}</span>
             </span>
             <ha-icon icon="mdi:information-outline"></ha-icon>
           </div>`
        : "";
    const active = this.shadowRoot.activeElement;
    const focused = active && active.matches("[data-action=node-menu], [data-action=node-choice]") ? { ...active.dataset } : null;
    this._listEl.innerHTML = `
      ${unavailable}
      ${gatewayRow}
      <h2>Channels · ${gateway.channels.filter((c) => matches(c.name, `#${c.name}`)).length}${
        canCreate
          ? `<button class="h2-action" data-action="new-channel" aria-label="New channel" title="New channel"><ha-icon icon="mdi:plus"></ha-icon></button>`
          : ""
      }</h2>
      ${channelItems || `<p class="empty">No matching channels</p>`}
      ${favouriteSection}
      ${otherSection}
    `;
    this._placeMenu();
    if (focused) {
      const selector = Object.entries(focused)
        .map(([key, value]) => `[data-${key}="${value}"]`)
        .join("");
      this._listEl.querySelector(selector)?.focus({ preventScroll: true });
    }
  }

  _listItem(gateway, conversation, { avatar, title, badge = "", trailing = "", meta = "", node = null }) {
    const summary = gateway.conversations[conversation];
    const unread = this._isUnread(gateway, conversation);
    const preview = summary
      ? `${summary.direction === "out" ? "You: " : ""}${summary.text}`
      : meta;
    const time = summary ? this._formatAgo(summary.ts) : "";
    const count = summary && summary.count ? summary.count : 0;
    const countPill = count
      ? `<span class="count" title="${count} message${count === 1 ? "" : "s"} stored">${count > 999 ? "999+" : count}</span>`
      : "";
    const selected = conversation === this._conversation;
    return `
      <div class="item ${selected ? "selected" : ""} ${unread ? "unread" : ""}" role="button" tabindex="0" data-conversation="${escapeHtml(
        conversation
      )}" ${node !== null ? `data-node="${node}"` : ""} ${selected ? 'aria-current="true"' : ""}>
        ${avatar}
        <span class="item-text">
          <span class="item-title">
            <span class="name">${escapeHtml(title)}</span>
            ${badge ? `<span class="badge">${escapeHtml(badge)}</span>` : ""}
            ${trailing}
            ${countPill}
            <span class="time">${escapeHtml(time)}</span>
          </span>
          <span class="preview">${escapeHtml(preview)}</span>
        </span>
        ${unread ? '<span class="dot" aria-label="unread"></span>' : ""}
      </div>
    `;
  }

  _renderThread({ keepScroll = false, place = null } = {}) {
    if (!this._headerEl) return;
    const gateway = this._gateway();
    const info = this._conversationInfo(gateway, this._conversation);
    this._showDraft(info);

    if (!gateway || !info) {
      this._headerEl.innerHTML = "";
      if (this._isChannelGone(gateway)) this._renderMessages({ stickToBottom: !keepScroll, place });
      else this._setMessagesHtml(`<p class="empty center">Select a channel or node to start chatting.</p>`);
      this._updateComposer();
      return;
    }

    let avatar;
    let title;
    let subtitle;
    if (info.kind === "channel") {
      avatar = this._channelAvatar(info);
      title = info.name;
      subtitle = info.public
        ? `Channel ${info.index} · public – anyone on the mesh can read it`
        : `Channel ${info.index} · encrypted`;
    } else {
      avatar = this._avatar(info.num, info.short_name);
      title = info.long_name;
      const parts = [info.user_id];
      if (info.ignored) parts.push("ignored – its messages do not arrive");
      if (info.last_heard) parts.push(`heard ${this._formatAgo(info.last_heard)} ago`);
      if (info.hops_away !== undefined && info.hops_away !== null) parts.push(`${info.hops_away} hops`);
      parts.push(info.has_public_key ? "end-to-end encrypted" : "no public key yet");
      subtitle = parts.join(" · ");
    }

    const detailsLabel = this._details ? "Hide details" : "Show details";
    this._headerEl.innerHTML = `
      <button class="icon-button back" data-action="back" aria-label="Back to conversations">
        <ha-icon icon="mdi:arrow-left"></ha-icon>
      </button>
      ${avatar}
      <button class="thread-title" data-action="details" title="${detailsLabel}">
        <span class="name">${escapeHtml(title)}</span>
        <span class="subtitle">${escapeHtml(subtitle)}</span>
      </button>
      <button class="icon-button ${this._details ? "active" : ""}" data-action="details" aria-label="${detailsLabel}" title="${detailsLabel}">
        <ha-icon icon="mdi:information-outline"></ha-icon>
      </button>
      ${
        gateway.can_clear
          ? `<button class="icon-button" data-action="clear" aria-label="Delete stored history" title="Delete stored history">
              <ha-icon icon="mdi:delete-sweep-outline"></ha-icon>
            </button>`
          : ""
      }
    `;

    this._textarea.placeholder =
      info.kind === "channel"
        ? `Message ${info.name}${info.public ? " (public)" : ""}`
        : `Message ${info.long_name}`;
    this._renderMessages({ stickToBottom: !keepScroll, place });
    this._updateComposer();
  }

  _setMessagesHtml(html) {
    if (html === this._messagesHtml) return;
    this._messagesHtml = html;
    this._messagesEl.innerHTML = html;
  }

  _isAtEnd(tolerance = 80) {
    const scroller = this._messagesEl;
    return scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < tolerance;
  }

  // what the reader sees: the first message in view, or the last one of all at the end of the conversation
  _readingPlace() {
    const scroller = this._messagesEl;
    if (!this._isThreadVisible() || !scroller.clientHeight) return null;
    const rows = [...scroller.querySelectorAll("[data-message]")];
    const top = scroller.getBoundingClientRect().top;
    const atEnd = this._isAtEnd(8);
    const row = atEnd ? rows.at(-1) : rows.find((r) => r.getBoundingClientRect().bottom > top);
    return row ? { id: row.dataset.message, offset: row.getBoundingClientRect().top - top, atEnd } : null;
  }

  // goes back to that place; from the end it goes to the first message added since, as far down as there are messages
  _showPlace({ id, offset, atEnd }) {
    const scroller = this._messagesEl;
    const rows = [...scroller.querySelectorAll("[data-message]")];
    const index = rows.findIndex((r) => r.dataset.message === id);
    const row = atEnd || index < 0 ? rows[index + 1] : rows[index];
    if (!row) {
      scroller.scrollTop = scroller.scrollHeight;
      return;
    }
    const top = row.getBoundingClientRect().top - scroller.getBoundingClientRect().top;
    scroller.scrollTop += top - (atEnd || index < 0 ? 0 : offset);
  }

  _renderMessages({ stickToBottom = false, place = null } = {}) {
    if (!this._messagesEl) return;
    const gateway = this._gateway();
    if (!gateway || !this._conversation) return;
    const key = `${this._entryId}|${this._conversation}`;
    const messages = this._messages.get(key);
    const scroller = this._messagesEl;
    const kept = place || this._readingPlace();

    if (!messages) {
      this._setMessagesHtml(`<p class="empty center">Loading…</p>`);
      return;
    }
    if (!messages.length) {
      this._setMessagesHtml(`<p class="empty center">No messages yet. Messages received or sent from here will appear in this conversation.</p>`);
      return;
    }

    const summary = gateway.conversations[this._conversation];
    const hasOlder = summary && summary.count > messages.length;
    let html = hasOlder ? `<button class="older" data-action="older">Load older messages</button>` : "";
    let lastDay = null;
    let lastSender = null;

    for (const m of messages) {
      const day = this._formatDay(m.ts);
      if (day !== lastDay) {
        html += `<div class="day"><span>${escapeHtml(day)}</span></div>`;
        lastDay = day;
        lastSender = null;
      }
      const outgoing = m.direction === "out";
      const continued = lastSender === `${m.direction}:${m.from}`;
      lastSender = `${m.direction}:${m.from}`;

      let footer = `<span class="time">${escapeHtml(this._formatTime(m.ts))}</span>`;
      if (outgoing) {
        const status = STATUS_ICONS[m.status] || STATUS_ICONS.sending;
        const label = m.error ? `${status.label}: ${m.error}` : status.label;
        footer += `<ha-icon class="status ${escapeHtml(m.status)}" icon="${status.icon}" title="${escapeHtml(
          label
        )}" aria-label="${escapeHtml(label)}"></ha-icon>`;
      }

      const sentBy = outgoing && m.sent_by ? `<span class="via">${escapeHtml(m.sent_by)} via Home Assistant</span>` : "";
      const signal = !outgoing && signalText(m) ? `<span class="via signal" title="${escapeHtml(signalTitle(m))}">${escapeHtml(signalText(m))}</span>` : "";
      const author =
        !outgoing && !continued
          ? `<button class="author" data-action="dm" data-conversation="node:${Number(m.from)}" title="Send a direct message">${escapeHtml(
              m.from_name
            )} <span>${escapeHtml(m.from_user_id || "")}</span></button>`
          : "";

      const replyButton =
        m.packet_id && m.status !== "failed"
          ? `<button class="reply-button" data-action="reply" data-id="${escapeHtml(m.id)}" aria-label="Reply" title="Reply"><ha-icon icon="mdi:reply"></ha-icon></button>`
          : "";

      html += `
        <div class="row ${outgoing ? "out" : "in"} ${continued ? "continued" : ""}" data-message="${escapeHtml(m.id)}">
          ${!outgoing ? (continued ? '<span class="avatar spacer"></span>' : this._avatar(m.from, m.from_short)) : ""}
          ${outgoing ? replyButton : ""}
          <div class="bubble ${m.status === "failed" ? "failed" : ""}">
            ${author}
            ${this._quoteHtml(m, gateway)}
            <div class="text">${escapeHtml(m.text)}</div>
            <div class="footer">${sentBy}${signal}${footer}</div>
          </div>
          ${!outgoing ? replyButton : ""}
        </div>`;
    }

    this._setMessagesHtml(html);
    if (stickToBottom) scroller.scrollTop = scroller.scrollHeight;
    else if (kept) this._showPlace(kept);
    this._markReadAtEnd();
  }

  // the quoted message of a reply: who said what, kept with the reply; clicking it jumps to the original
  _quoteHtml(message, gateway) {
    if (!message.reply_to) return "";
    const quote = message.reply_preview;
    if (!quote) return `<div class="quote"><span class="quote-text">Reply to an earlier message</span></div>`;
    const own = gateway.gateway && quote.from === gateway.gateway.num;
    return `<div class="quote" data-action="goto" data-id="${escapeHtml(quote.id)}" role="button" tabindex="0"><span class="quote-name">${escapeHtml(
      own ? "You" : quote.name
    )}</span><span class="quote-text">${escapeHtml(quote.text)}</span></div>`;
  }

  _updateComposer() {
    if (!this._textarea) return;
    const gateway = this._gateway();
    const notice = gateway ? this._gatewayNotice(gateway) : "";
    const isChannelGone = this._isChannelGone(gateway);
    const enabled = !!(gateway && this._conversation && !notice && !isChannelGone);
    const text = this._textarea.value.trim();
    const length = gateway ? this._composedLength(text) : 0;
    const max = gateway ? gateway.max_bytes : 200;
    const tooLong = length > max;

    if (this._textarea.value) this._draftNotice = "";
    const draftNotice = isChannelGone ? CHANNEL_GONE_TEXT : this._draftNotice;
    this._draftNoticeEl.hidden = !draftNotice;
    this._draftNoticeEl.textContent = draftNotice;
    this._offlineEl.hidden = !notice;
    this._offlineEl.textContent = notice;
    const clearButton = this._headerEl.querySelector("[data-action=clear]");
    if (clearButton) clearButton.disabled = this._isUnconfirmedChannel(gateway, this._conversation);
    this._textarea.disabled = !enabled;
    this._emojiButton.disabled = !enabled;
    this._sendButton.disabled = !enabled || !text || tooLong || !!this._sending;
    this._counter.textContent = text ? `${length}/${max}` : "";
    this._counter.classList.toggle("over", tooLong);
    this._counter.title = gateway && gateway.prefix ? `Includes the prefix "${gateway.prefix}: "` : "";
  }

  // ---------- details pane ----------

  _renderDetails({ keepError = false } = {}) {
    const el = this._detailsEl;
    if (!el) return;
    const details = this._details;
    const gateway = this._gateway();
    if (!details || !gateway) {
      el.hidden = true;
      el.innerHTML = "";
      this._detailsErrorEl = null;
      this._unmountMap();
      return;
    }

    if (details.kind === "new-channel") this._leaveMissingSlot(gateway, details);
    const conversation = details.kind === "channel" ? `channel:${details.id}` : `node:${details.id}`;
    const ownGateway = details.kind === "node" && gateway.gateway && details.id === gateway.gateway.num;
    const info = (ownGateway ? gateway.gateway : this._conversationInfo(gateway, conversation)) || {};
    const data = details.data;
    const subject = data || info;

    let header;
    if (details.kind === "new-channel") {
      header = `
        <span class="avatar channel" aria-hidden="true"><ha-icon icon="mdi:plus"></ha-icon></span>
        <div class="details-title">
          <div class="name">New channel</div>
          <div class="subtitle">on ${escapeHtml(gateway.gateway.long_name || gateway.title)}</div>
        </div>`;
    } else if (details.kind === "channel") {
      header = `
        ${this._channelAvatar(subject)}
        <div class="details-title">
          <div class="name">${escapeHtml(subject.name || `Channel ${details.id}`)}</div>
          <div class="subtitle">Channel ${details.id} · ${escapeHtml(
            data ? prettyEnum(data.role) : subject.primary ? "Primary" : "Secondary"
          )}</div>
        </div>`;
    } else {
      header = `
        ${this._avatar(details.id, subject.short_name)}
        <div class="details-title">
          <div class="name">${escapeHtml(subject.long_name || info.user_id || "")}</div>
          <div class="subtitle">${escapeHtml(subject.short_name || "")} · ${escapeHtml(subject.user_id || "")}</div>
        </div>
        ${data && !data.is_gateway ? this._star(data, { canFavorite: gateway.can_favorite, large: true }) : ""}
        ${data ? this._ignoreButton(data, { canIgnore: gateway.can_ignore, busy: this._ignoring.has(`${gateway.entry_id}|${details.id}`) }) : ""}`;
    }

    let body;
    if (details.error) {
      body = `<p class="empty">${escapeHtml(details.error)}</p>`;
    } else if (details.kind === "new-channel") {
      body = this._channelForm(null, details);
    } else if (!data) {
      body = `<p class="empty">Loading…</p>`;
    } else if (details.kind === "channel") {
      body = this._channelDetailsBody(data, details);
    } else {
      body = this._nodeDetailsBody(data, details);
    }

    // the periodic gateway refresh re-renders the pane; keep what the user typed into a channel form
    const previousForm = el.querySelector("form.channel-form");
    const draft = previousForm ? this._channelFormDraft(previousForm) : null;
    const previousSettings = el.querySelector("form.settings-form");
    const settingsDraft = previousSettings ? this._settingsFormDraft(previousSettings) : null;
    const scrolled = el.querySelector(".details-body")?.scrollTop;
    const active = this.shadowRoot.activeElement;
    const typing = previousSettings?.contains(active) ? { selector: this._formSelector(active), caret: [active.selectionStart, active.selectionEnd] } : null;

    el.hidden = false;
    el.innerHTML = `
      <header class="details-header">
        <button class="icon-button" data-action="close-details" aria-label="Close details" title="Close details">
          <ha-icon icon="${this._narrow ? "mdi:arrow-left" : "mdi:close"}"></ha-icon>
        </button>
        ${header}
      </header>
      <div class="error" role="alert" hidden></div>
      <div class="details-body">${body}</div>
    `;
    const isOwnError = !!this._shownError && this._shownError.el === this._detailsErrorEl;
    this._detailsErrorEl = el.querySelector(".error");
    this._moveError({ keepError: keepError && isOwnError });
    const form = el.querySelector("form.channel-form");
    if (form && draft && draft.index === form.dataset.index) this._restoreChannelFormDraft(form, draft);
    else if (form && details.draft) {
      // reopened after it was submitted; the slot can have changed since and is already chosen in the form
      const { index, ...fields } = details.draft.fields;
      this._restoreChannelFormDraft(form, { fields });
    }
    const settingsForm = el.querySelector("form.settings-form");
    if (settingsForm) this._settingsAsRead = this._channelFormDraft(settingsForm).fields;
    if (settingsForm && settingsDraft && previousSettings.dataset.settings === settingsForm.dataset.settings) {
      this._restoreChannelFormDraft(settingsForm, settingsDraft);
      this._showRoleHint(settingsForm);
      this._limitPresets(settingsForm, settingsDraft.fields.modem_preset);
      this._restoreFocus(settingsForm, typing);
      el.querySelector(".details-body").scrollTop = scrolled;
    }
    const slot = form && details.kind === "new-channel" ? this._formField(form, "index") : null;
    if (slot && slot.value) {
      details.id = Number(slot.value);
      form.dataset.index = slot.value;
    }

    const mapContainer = el.querySelector(".map");
    if (mapContainer) {
      this._mountMap(mapContainer, this._nodeMapPoints(details.data), details);
    } else {
      this._unmountMap();
    }
  }

  _section(title, rows) {
    const items = rows.filter((row) => row && isSet(row[1]));
    if (!items.length) return "";
    return `
      <h3>${escapeHtml(title)}</h3>
      <dl class="kv">${items
        .map(([key, value, raw]) => `<dt>${escapeHtml(key)}</dt><dd>${raw ? value : escapeHtml(value)}</dd>`)
        .join("")}</dl>`;
  }

  _gatewaySettings(node, details) {
    if (!node.gateway_info || !this._gateway()?.can_edit_settings) return "";
    const setting = GATEWAY_SETTINGS[details.editing];
    if (!setting) {
      const buttons = Object.entries(GATEWAY_SETTINGS).map(
        ([name, { icon, label }]) =>
          `<button type="button" class="chip-button" data-action="edit-settings" data-settings="${name}"><ha-icon icon="${icon}"></ha-icon>${label}</button>`
      );
      return `<h3>Settings</h3><div class="actions">${buttons.join("")}</div>`;
    }
    return `
      <h3>${setting.label}</h3>
      <form class="settings-form edit-form" data-settings="${details.editing}">
        <fieldset ${details.busy ? "disabled" : ""}>
          ${setting.fields(node)}
          ${details.failure ? `<div class="error" role="alert">${escapeHtml(details.failure)}</div>` : ""}
          <div class="actions">
            <button type="submit" class="chip-button primary"><ha-icon icon="mdi:content-save-outline"></ha-icon>${details.busy ? "Saving…" : "Save changes"}</button>
            <button type="button" class="chip-button" data-action="edit-settings"><ha-icon icon="mdi:close"></ha-icon>Cancel</button>
          </div>
        </fieldset>
        <p class="hint">${setting.hint}</p>
      </form>`;
  }

  _showRoleHint(form) {
    const role = this._formField(form, "role")?.value;
    form.querySelectorAll("[data-role]").forEach((hint) => (hint.hidden = hint.dataset.role !== role));
  }

  // the modem presets the chosen region allows; one it does not allow gives way to the region's default
  _limitPresets(form, preset = this._formField(form, "modem_preset")?.value) {
    const info = this._details?.data?.gateway_info;
    const region = this._formField(form, "region")?.value;
    if (!info || !isSet(region)) return;
    this._formField(form, "modem_preset").innerHTML = loraPresetOptions(info, region, preset);
  }

  _editSettings(name) {
    if (!this._details || this._details.busy) return;
    Object.assign(this._details, { editing: name || null, failure: null });
    this._renderDetails();
    this._detailsEl.querySelector("form.settings-form :is(input, select)")?.focus();
  }

  async _saveSettings(form) {
    const details = this._details;
    const gateway = this._gateway();
    if (!details || !details.data || !gateway || details.busy) return;
    const name = form.dataset.settings;
    const { values, lines, error, warning } = GATEWAY_SETTINGS[name].read((field) => this._formField(form, field), details.data);
    const problem = this._gatewayNotice(gateway) || error || (lines.length ? "" : "Nothing changed");
    if (problem) {
      this._showError(problem);
      return;
    }
    const prompt = `Save these changes to ${gateway.gateway.long_name || gateway.title}?\n\n${lines.map((line) => `• ${line}`).join("\n")}`;
    // eslint-disable-next-line no-alert
    if (!window.confirm(warning ? `${prompt}\n\n${warning}` : prompt)) return;
    Object.assign(details, { busy: "settings", failure: null });
    if (values.region) this._entryReloads.set(gateway.entry_id, Infinity);
    this._outdateGatewayDetails(gateway.entry_id);
    this._renderDetails();
    try {
      await this._hass.callWS({ type: `meshtastic/chat/gateway/${name}`, entry_id: gateway.entry_id, ...values });
      details.editing = null;
    } catch (err) {
      details.failure = errorText(err); // stays in the form, as the pane is drawn again when the node reconnects
    }
    // after a failure as well: the node can have stored the change, or a part of it
    this._outdateGatewayDetails(gateway.entry_id);
    if (this._details === details) await this._readDetails(details).catch(() => {}); // stays outdated, read again later
    await this._loadGateways({ keepOnError: true });
    details.busy = null;
    if (values.region) this._entryReloads.set(gateway.entry_id, Date.now() + ENTRY_RELOAD_MS);
    if (this._details === details) this._renderDetails();
    else if (details.failure) {
      // the pane was closed, opened again or shows something else meanwhile
      this._showError(`Could not save the settings of ${gateway.gateway.long_name || gateway.title}: ${details.failure}`);
    }
    this._refreshOutdatedDetails();
  }

  // Around a change and when the connection comes or goes, what was read from the gateway may no longer be true. That
  // concerns the pane that is open now, which can be another one than the change was made in.
  _outdateGatewayDetails(entryId) {
    const details = this._details;
    const gateway = this._gateways.find((g) => g.entry_id === entryId);
    if (!gateway || !details || details.entryId !== entryId || details.kind !== "node" || details.id !== gateway.gateway.num) return;
    details.outdated = true;
    details.reads += 1; // the answer to a read still under way does not count
  }

  // The first region loads the entry again, and it is not listed meanwhile. Its gateway stays, as offline.
  _keepReloadingGateways(gateways) {
    let isKept = false;
    this._gateways.forEach((gateway, index) => {
      if (!(Date.now() < this._entryReloads.get(gateway.entry_id)) || gateways.some((g) => g.entry_id === gateway.entry_id)) return;
      gateways.splice(index, 0, Object.assign(gateway, { available: false, targets_loaded: false }));
      isKept = true;
    });
    return isKept;
  }

  // the first region gives a node with firmware 2.8 another number; its open pane goes on with that one
  _followGatewayNumber(gateways) {
    const details = this._details;
    const number = (list) => list.find((g) => g.entry_id === details?.entryId)?.gateway.num;
    const [before, now] = [number(this._gateways), number(gateways)];
    if (details?.kind !== "node" || details.id !== before || !isSet(now) || now === before) return;
    Object.assign(details, { id: now, outdated: true, reads: details.reads + 1 });
  }

  // reads what the pane shows; of overlapping reads only the last one counts
  async _readDetails(details) {
    details.reads += 1;
    const read = details.reads;
    const target = details.kind === "channel" ? { type: "meshtastic/chat/channel", index: details.id } : { type: "meshtastic/chat/node", node_id: details.id };
    const data = await this._hass.callWS({ ...target, entry_id: details.entryId });
    if (details.reads === read) Object.assign(details, { data, error: null, outdated: false });
    else if (!details.data) details.data = data; // better than nothing until it is read again
  }

  // a failure waits for the next load
  async _refreshOutdatedDetails() {
    const details = this._details;
    const gateway = this._gateways.find((g) => g.entry_id === details?.entryId);
    if (!details || !details.outdated || details.loading || details.busy || !gateway || this._gatewayNotice(gateway)) return;
    try {
      await this._readDetails(details);
    } catch {
      return;
    }
    if (this._details !== details || details.outdated) return;
    this._renderDetails({ keepError: true });
  }

  _nodeDetailsBody(node, details) {
    const yesNo = (value) => (value ? "yes" : "no");
    const identity = this._section("Node", [
      ["User ID", node.user_id],
      ["Hardware", isSet(node.hw_model) ? prettyModel(node.hw_model) : null],
      ["Role", isSet(node.role) ? prettyEnum(node.role) : null],
      ["Licensed operator", node.is_licensed ? "yes" : null],
      ["Gateway", node.is_gateway ? "this is the connected node" : null],
    ]);

    const g = node.gateway_info;
    const gauges = g ? this._gatewayGauges(node, g) : "";
    const a = node.activity;
    const messages = a
      ? this._section("Messages", [
          [
            "From this node",
            a.total ? `${a.total} stored (${a.direct} direct, ${a.channels} on channels)` : "none stored yet",
          ],
          ["Last message", a.last_ts ? this._formatDateTimeAgo(a.last_ts) : null],
        ])
      : "";
    const gatewaySection = g
      ? this._section("Gateway", [
          ["Home Assistant entry", g.title],
          ["Firmware", g.firmware_version],
          ["Hardware", isSet(g.hw_model) ? prettyModel(g.hw_model) : null],
          ["Role", isSet(g.role) ? prettyEnum(g.role) : null],
          ["Region", isSet(g.region) ? prettyEnum(g.region).toUpperCase() : null],
          ["Modem preset", isSet(g.modem_preset) ? prettyEnum(g.modem_preset) : null],
          ["Hop limit", isSet(g.hop_limit) ? String(g.hop_limit) : null],
          ["TX power", isSet(g.tx_power) ? `${g.tx_power} dBm` : null],
          ["Transmit", g.tx_enabled === false ? "disabled" : null],
          ["MQTT", g.mqtt_enabled ? "enabled" : "disabled"],
          ["Channels", String(g.channels)],
          ["Nodes known", String(g.nodes_known)],
          ["Mesh Chat panel", `build ${PANEL_BUILD}`],
        ])
      : "";

    const radio = node.is_gateway ? "" : this._section("Radio", [
      ["Last heard", node.last_heard ? this._formatDateTimeAgo(node.last_heard) : "never"],
      ["Hops away", isSet(node.hops_away) ? String(node.hops_away) : null],
      ["SNR", isSet(node.snr) ? `${formatNumber(node.snr, 1)} dB` : null],
      ["RSSI", isSet(node.rssi) ? `${formatNumber(node.rssi, 0)} dBm` : null],
      ["Via MQTT", node.via_mqtt ? "yes" : null],
      ["Heard on channel", isSet(node.channel) ? String(node.channel) : null],
    ]);

    const metrics = this._section("Device", [
      ["Battery", isSet(node.battery_level) ? batteryText(node.battery_level) : null],
      ["Voltage", isSet(node.voltage) ? `${formatNumber(node.voltage, 2)} V` : null],
      ["Channel utilisation", isSet(node.channel_utilization) ? `${formatNumber(node.channel_utilization, 1)} %` : null],
      ["Air utilisation (TX)", isSet(node.air_util_tx) ? `${formatNumber(node.air_util_tx, 1)} %` : null],
      ["Uptime", isSet(node.uptime_seconds) ? formatDuration(node.uptime_seconds) : null],
    ]);

    const security = this._section("Security", [
      ["Favourite", node.is_gateway ? null : yesNo(node.favorite)],
      ["Public key", node.has_public_key ? "known – direct messages are end-to-end encrypted" : "not received yet"],
      ["Ignored", node.ignored ? "yes" : null],
    ]);

    let position;
    const p = node.position;
    if (p) {
      const rows = [
        ["Coordinates", `${formatNumber(p.latitude, 5)}, ${formatNumber(p.longitude, 5)}`],
        ["Altitude", isSet(p.altitude) ? `${p.altitude} m` : null],
        [
          "Precision",
          p.accuracy === 0 ? "full" : isSet(p.accuracy) ? `about ${formatDistance(p.accuracy)}` : null,
        ],
        ["Received", p.time ? this._formatDateTimeAgo(p.time) : null],
        [
          "From the gateway",
          isSet(p.distance) && !node.is_gateway ? `${formatDistance(p.distance)} · ${p.bearing}° ${compassPoint(p.bearing)}` : null,
        ],
      ];
      position = `
        ${this._section("Position", rows)}
        <div class="map"></div>
        <p class="hint map-status" hidden></p>
        <div class="actions">
          <button class="chip-button" data-action="open-map" data-node="${node.num}"><ha-icon icon="mdi:map"></ha-icon>Open the map</button>
        </div>`;
    } else {
      position = `${this._section("Position", [["Position", "not received yet"]])}`;
    }

    const homeAssistant = node.device_id
      ? `<h3>Home Assistant</h3>
         <div class="actions">
           <button class="chip-button" data-action="navigate" data-href="/config/devices/device/${escapeHtml(node.device_id)}">
             <ha-icon icon="mdi:devices"></ha-icon>Open device
           </button>
         </div>`
      : `<h3>Home Assistant</h3><p class="hint">No device for this node yet. Nodes selected in the integration options get a device with sensors and a tracker.</p>`;

    const busy = details.busy;
    const telemetryOptions = TELEMETRY_TYPES.map(
      ([value, label]) => `<option value="${value}" ${value === this._telemetryType ? "selected" : ""}>${label}</option>`
    ).join("");
    const requestButton = (key) =>
      `<button class="chip-button primary" data-action="request" data-request="${key}" ${busy ? "disabled" : ""}>
         <ha-icon icon="${NODE_REQUESTS[key].icon}"></ha-icon>${busy === key ? NODE_REQUESTS[key].busy : NODE_REQUESTS[key].label}
       </button>`;
    const actions = node.is_gateway
      ? ""
      : `
      <h3>Ask the node</h3>
      <div class="actions">
        <label class="select-field">
          <select class="telemetry-type" aria-label="Telemetry type" ${busy ? "disabled" : ""}>${telemetryOptions}</select>
        </label>
        ${requestButton("telemetry")}
        ${requestButton("position")}
        ${requestButton("traceroute")}
      </div>
      <p class="hint">Requests go over the mesh and can take up to a minute; the reply updates the values above.</p>
      ${["telemetry", "position", "traceroute"].map((key) => this._requestResult(key, details.results[key], node)).join("")}`;

    return gauges + identity + gatewaySection + this._gatewaySettings(node, details) + radio + messages + metrics + position + security + homeAssistant + actions;
  }

  // the markers of the details map: the node itself and, for other nodes, the gateway to show the distance
  _nodeMapPoints(node) {
    const p = node && node.position;
    if (!p) return [];
    const points = [
      { num: node.num, short_name: node.short_name, long_name: node.long_name, latitude: p.latitude, longitude: p.longitude, accuracy: p.accuracy },
    ];
    if (node.gateway_position && !node.is_gateway) points.push(node.gateway_position);
    return points;
  }

  // ring gauges with the gateway's key numbers; the colour follows the usual thresholds
  _gatewayGauges(node, g) {
    const level = (value, warn, bad, inverted = false) => {
      if (!isSet(value)) return "";
      const v = inverted ? 100 - value : value;
      return v >= bad ? "bad" : v >= warn ? "warn" : "good";
    };
    const ring = (fraction, text, label, cls, title) => {
      const r = 20;
      const c = 2 * Math.PI * r;
      const f = Math.max(0, Math.min(1, fraction ?? 0));
      return `
        <div class="gauge ${cls}" title="${escapeHtml(title || label)}">
          <svg viewBox="0 0 52 52" aria-hidden="true">
            <circle class="track" cx="26" cy="26" r="${r}"></circle>
            <circle class="value" cx="26" cy="26" r="${r}" stroke-dasharray="${(f * c).toFixed(1)} ${c.toFixed(1)}"></circle>
          </svg>
          <span class="gauge-text">${escapeHtml(text)}</span>
          <span class="gauge-label">${escapeHtml(label)}</span>
        </div>`;
    };
    const util = node.channel_utilization;
    const air = node.air_util_tx;
    const battery = node.battery_level;
    const plugged = isSet(battery) && battery > 100;
    return `
      <div class="gauges">
        ${ring(isSet(util) ? util / 100 : 0, isSet(util) ? `${formatNumber(util, 0)}%` : "–", "Channel", level(util, 25, 50), "Channel utilisation")}
        ${ring(isSet(air) ? air / 100 : 0, isSet(air) ? `${formatNumber(air, 1)}%` : "–", "TX air", level(air, 5, 10), "Air utilisation (transmit)")}
        ${ring(
          plugged ? 1 : isSet(battery) ? battery / 100 : 0,
          plugged ? "AC" : isSet(battery) ? `${battery}%` : "–",
          "Battery",
          plugged ? "good" : level(battery, 50, 80, true),
          plugged ? "Plugged in" : "Battery"
        )}
        ${ring(1, String(g.nodes_known), "Nodes", "neutral", "Nodes known to the gateway")}
        ${ring(1, String(g.messages_today), "Messages", "neutral", `Messages today (${g.messages_total} stored)`)}
      </div>`;
  }

  _requestResult(key, result, node) {
    if (!result) return "";
    const what = NODE_REQUESTS[key].label.replace("Request ", "");
    const title = `${what.charAt(0).toUpperCase()}${what.slice(1)} · ${this._formatTime(result.ts)}`;
    if (!result.ok) {
      return `<div class="result failed"><div class="result-title">${escapeHtml(title)}</div>${escapeHtml(result.error)}</div>`;
    }
    const data = result.result || {};
    let body;
    if (key === "traceroute") {
      body = this._routeHtml(data, node);
    } else {
      let values = data;
      if (key === "telemetry") {
        const metricsKey = Object.keys(data).find((k) => k.endsWith("Metrics")) || null;
        values = metricsKey ? data[metricsKey] : data;
      } else {
        values = {
          latitude: data.latitude,
          longitude: data.longitude,
          altitude: data.altitude,
          satsInView: data.satsInView,
          time: data.time ? this._formatDateTime(data.time) : undefined,
        };
      }
      const rows = Object.entries(values)
        .filter(([, v]) => isSet(v) && typeof v !== "object")
        .map(([k, v]) => (key === "telemetry" ? formatMetric(k, v) : [prettyKey(k), formatNumber(v)]));
      body = rows.length
        ? `<dl class="kv">${rows.map(([k, v]) => `<dt>${escapeHtml(k)}</dt><dd>${escapeHtml(v)}</dd>`).join("")}</dl>`
        : `<span>The node answered without values${key === "telemetry" ? " for this telemetry type" : ""}.</span>`;
    }
    return `<div class="result"><div class="result-title">${escapeHtml(title)}</div>${body}</div>`;
  }

  _routeHtml(route, node) {
    const gateway = this._gateway();
    const names = route.nodes || {};
    const label = (num) => {
      const known = names[String(num)];
      if (known) return known.short_name || known.long_name || known.user_id;
      if (gateway && gateway.gateway.num === num) return gateway.gateway.short_name || "gateway";
      return `!${Number(num).toString(16).padStart(8, "0")}`;
    };
    const title = (num) => {
      const known = names[String(num)];
      return known ? `${known.long_name} (${known.user_id})` : "";
    };
    const chain = (hops, snrs, from, to) => {
      const stops = [from, ...(hops || []), to];
      const parts = [];
      stops.forEach((num, i) => {
        if (i > 0) {
          const snr = snrs && snrs[i - 1] !== undefined && snrs[i - 1] !== -128 ? `${(snrs[i - 1] / 4).toFixed(1)} dB` : "";
          parts.push(`<span class="arrow" title="${escapeHtml(snr)}">→${snr ? `<small>${escapeHtml(snr)}</small>` : ""}</span>`);
        }
        parts.push(`<span class="hop" title="${escapeHtml(title(num))}">${escapeHtml(label(num))}</span>`);
      });
      return `<div class="route">${parts.join("")}</div>`;
    };
    const gatewayNum = gateway ? gateway.gateway.num : null;
    const relays = (route.route || []).length;
    let html = `<div class="route-label">Towards ${escapeHtml(label(node.num))} (${relays === 0 ? "direct" : `${relays} relay${relays === 1 ? "" : "s"}`})</div>`;
    html += chain(route.route, route.snrTowards, gatewayNum, node.num);
    if (route.routeBack && route.routeBack.length) {
      html += `<div class="route-label">Back</div>${chain(route.routeBack, route.snrBack, node.num, gatewayNum)}`;
    }
    return html;
  }

  _channelForm(channel, details) {
    const gateway = this._gateway();
    const creating = !channel;
    const primary = !creating && channel.role === "PRIMARY";
    const busy = details.busy;
    const noSlot = creating && !busy && !(gateway.free_channel_indexes || []).length;
    const isTaken = creating && !busy && !!this._triedSlotChannel(gateway, details);
    const currentBits = creating ? 32 : channel.position_precision_bits || 0;
    const bits = PRECISION_BITS.includes(currentBits) ? PRECISION_BITS : [...PRECISION_BITS, currentBits].sort((a, b) => a - b);
    const precisionOptions = bits
      .map((b) => `<option value="${b}" ${b === currentBits ? "selected" : ""}>${escapeHtml(precisionLabel(b))}</option>`)
      .join("");
    const keyOptions = KEY_CHOICES.filter(([value]) => (creating ? value !== "keep" : true))
      .map(([value, label]) => `<option value="${value}">${escapeHtml(label)}</option>`)
      .join("");
    const indexField = creating
      ? `<label>Slot
           <select name="index" ${busy ? "disabled" : ""}>${this._newChannelSlots(gateway, details)
             .map((i) => `<option value="${i}" ${i === details.id ? "selected" : ""}>Channel ${i}</option>`)
             .join("")}</select>
         </label>${noSlot ? `<p class="hint" role="status">${escapeHtml(this._gatewayNotice(gateway) || NO_SLOT_TEXT)}</p>` : ""}${this._triedSlotNotice(gateway, details)}`
      : "";
    const keyField = primary
      ? `<p class="hint">The key of the primary channel can only be changed in the Meshtastic app: a wrong key cuts the gateway off the mesh.</p>`
      : `<label>Key
           <select name="key" ${busy ? "disabled" : ""}>${keyOptions}</select>
         </label>
         <input name="custom_key" placeholder="Key in base64 (16 or 32 bytes)" aria-label="Key in base64" hidden ${busy ? "disabled" : ""}>`;
    return `
      <h3>${creating ? "Settings" : "Edit channel"}</h3>
      <form class="channel-form edit-form" data-index="${creating ? details.id : channel.index}">
        ${indexField}
        <label>Name
          <input name="name" maxlength="${gateway.channel_name_max_bytes}" value="${escapeHtml(creating ? "" : channel.settings_name || "")}" placeholder="${
            creating ? `Up to ${gateway.channel_name_max_bytes} characters` : "Empty keeps the default name"
          }" ${busy ? "disabled" : ""}>
        </label>
        ${keyField}
        <label class="check"><input type="checkbox" name="uplink_enabled" ${!creating && channel.uplink_enabled ? "checked" : ""} ${busy ? "disabled" : ""}> Uplink to MQTT</label>
        <label class="check"><input type="checkbox" name="downlink_enabled" ${!creating && channel.downlink_enabled ? "checked" : ""} ${busy ? "disabled" : ""}> Downlink from MQTT</label>
        <label>Position sharing
          <select name="position_precision" ${busy ? "disabled" : ""}>${precisionOptions}</select>
        </label>
        <div class="actions">
          <button type="submit" class="chip-button primary" ${busy || noSlot || isTaken ? "disabled" : ""}>
            <ha-icon icon="${creating ? "mdi:plus" : "mdi:content-save-outline"}"></ha-icon>${busy || (creating ? "Create channel" : "Save changes")}
          </button>
          ${
            !creating && !primary
              ? `<button type="button" class="chip-button danger" data-action="disable-channel" ${busy ? "disabled" : ""}>
                   <ha-icon icon="mdi:cancel"></ha-icon>Disable channel
                 </button>`
              : ""
          }
        </div>
        <p class="hint">Changes are confirmed before they are sent and the gateway applies them immediately.</p>
      </form>`;
  }

  _channelShare(channel) {
    if (!channel.url) return "";
    return `
      <h3>Share</h3>
      <div class="qr" role="img" aria-label="QR code with the settings of this channel">${qrSvg(channel.url)}</div>
      <p class="hint">Scan with the Meshtastic app to add this channel. The code contains the key, so share it only with people who should read the channel.</p>
      <div class="actions">
        <button class="chip-button" data-action="copy" data-text="${escapeHtml(channel.url)}"><ha-icon icon="mdi:content-copy"></ha-icon>Copy link</button>
        <a class="chip-button" href="${escapeHtml(channel.url)}" target="_blank" rel="noopener"><ha-icon icon="mdi:open-in-new"></ha-icon>Open link</a>
        ${
          channel.url_all
            ? `<button class="chip-button" data-action="copy" data-text="${escapeHtml(channel.url_all)}"><ha-icon icon="mdi:content-copy"></ha-icon>Copy link with all channels</button>`
            : ""
        }
      </div>`;
  }

  _channelDetailsBody(channel, details) {
    const gateway = this._gateway();
    const manage = gateway && gateway.can_manage_channels;
    const onOff = (value) => (value ? "on" : "off");
    let encryption;
    if (channel.public) {
      encryption = channel.key_bytes === 0 ? "none – messages are sent in clear text" : "default key – anyone in range can read it";
    } else if (channel.key_bytes === 16) {
      encryption = "AES-128, private key";
    } else if (channel.key_bytes === 32) {
      encryption = "AES-256, private key";
    } else if (channel.key_bytes === null) {
      encryption = "unknown key";
    } else {
      encryption = `private key (${channel.key_bytes} bytes)`;
    }
    const bits = channel.position_precision_bits;
    let precision;
    if (!bits) precision = "positions are not shared on this channel";
    else if (channel.position_precision === 0) precision = "full precision";
    else precision = `about ${formatDistance(channel.position_precision)}`;

    const settings = this._section("Channel", [
      ["Index", String(channel.index)],
      ["Role", prettyEnum(channel.role)],
      ["Encryption", encryption],
      ["Position sharing", precision],
      ["Muted on the gateway", channel.client_muted ? "yes" : null],
    ]);

    const g = channel.gateway || {};
    const mqtt = this._section("MQTT", [
      ["Uplink to MQTT", onOff(channel.uplink_enabled)],
      ["Downlink from MQTT", onOff(channel.downlink_enabled)],
      ["Gateway MQTT", g.mqtt_enabled ? `enabled${g.mqtt_address ? ` (${g.mqtt_address})` : ""}` : "disabled"],
      ["MQTT encryption", g.mqtt_enabled ? onOff(g.mqtt_encryption_enabled) : null],
    ]);
    const mqttHint =
      (channel.uplink_enabled || channel.downlink_enabled) && !g.mqtt_enabled
        ? `<p class="hint">Uplink and downlink only take effect while MQTT is enabled on the gateway.</p>`
        : "";

    const radio = this._section("Gateway radio", [
      ["Region", isSet(g.region) ? prettyEnum(g.region).toUpperCase() : null],
      ["Modem preset", isSet(g.modem_preset) ? prettyEnum(g.modem_preset) : null],
      ["Hop limit", isSet(g.hop_limit) ? String(g.hop_limit) : null],
      ["Store and forward", g.store_forward_enabled ? "enabled" : null],
    ]);

    const a = channel.activity || {};
    const activity = this._section("Activity in Home Assistant", [
      ["Messages kept", a.messages ? `${a.messages} (${a.received} received, ${a.sent} sent)` : "none yet"],
      ["First message", a.first_ts ? this._formatDateTime(a.first_ts) : null],
      ["Last message", a.last_ts ? this._formatDateTimeAgo(a.last_ts) : null],
    ]);
    const nodes = (a.nodes || []).length
      ? `<h3>Nodes heard on this channel</h3>
         <div class="node-list">${a.nodes
           .map(
             (n) => `
          <button class="node-row" data-action="open-conversation" data-conversation="${escapeHtml(n.conversation)}" title="Open direct messages">
            ${this._avatar(n.num, n.short_name)}
            <span class="item-text">
              <span class="item-title"><span class="name">${escapeHtml(n.long_name)}</span><span class="time">${escapeHtml(
                this._formatAgo(n.last_ts)
              )}</span></span>
              <span class="preview">${escapeHtml(n.user_id || "")} · ${n.count} message${n.count === 1 ? "" : "s"}</span>
            </span>
          </button>`
           )
           .join("")}</div>`
      : "";

    // editing and sharing come right after the settings; the activity list below can be long on a busy mesh
    const management = manage ? this._channelForm(channel, details) + this._channelShare(channel) : "";
    return settings + management + mqtt + mqttHint + radio + activity + nodes;
  }
}

customElements.define("meshtastic-chat-panel", MeshtasticChatPanel);
