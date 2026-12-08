/* SimVoice 网页版
 *
 * 页面结构、文案和接口都对照 iOS App。网页不能做的（扬声器/蓝牙切换、CallKit、后台保活、
 * 端上翻译和摘要）不放假按钮。只在页面打开期间注册 SIP；关掉页面就注销，不接收后台来电。
 * 令牌只放在 sessionStorage（关闭标签页即清除）。
 */
(() => {
  "use strict";

  const WEB_VERSION = "20261207a";
  const POLL_MS = 10000;   // 新短信和通话最多延迟约 10 秒；后台标签页可能被浏览器放慢

  const $ = (id) => document.getElementById(id);
  const audio = $("remote-audio");
  const voiceAudio = $("voice-audio");

  // ------------------------------------------------------------ 图标

  const ICON = {
    gear: `<svg viewBox="0 0 24 24" class="line"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.9 2.9l-.1-.1a1.7 1.7 0 0 0-2.9 1.2V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-2.9-1.2l-.1.1a2 2 0 1 1-2.9-2.9l.1-.1a1.7 1.7 0 0 0-1.2-2.9H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.2-2.9l-.1-.1a2 2 0 1 1 2.9-2.9l.1.1a1.7 1.7 0 0 0 1.9.3h.1a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 2.9 1.2l.1-.1a2 2 0 1 1 2.9 2.9l-.1.1a1.7 1.7 0 0 0-.3 1.9v.1a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1Z"/></svg>`,
    compose: `<svg viewBox="0 0 24 24" class="line"><path d="M12 4H6a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-6"/><path d="M18.4 3.6a2 2 0 0 1 2.9 2.9L12.5 15.3 9 16l.7-3.5 8.7-8.9Z"/></svg>`,
    plus: `<svg viewBox="0 0 24 24" class="line"><path d="M12 5v14M5 12h14"/></svg>`,
    filter: `<svg viewBox="0 0 24 24" class="line"><circle cx="12" cy="12" r="10"/><path d="M7 9h10M9 13h6M11 17h2"/></svg>`,
    chevDown: `<svg viewBox="0 0 24 24" class="line chev" style="stroke-width:3.4"><path d="m5 9 7 7 7-7"/></svg>`,
    chevRight: `<svg viewBox="0 0 24 24" class="line chev-right" style="stroke-width:2.6"><path d="m9 5 7 7-7 7"/></svg>`,
    back: `<svg viewBox="0 0 24 24" class="line" style="stroke-width:2.4"><path d="m15 4-8 8 8 8"/></svg>`,
    check: `<svg viewBox="0 0 24 24" class="line" style="stroke-width:2.6"><path d="m5 12 5 5 9-10"/></svg>`,
    xmark: `<svg viewBox="0 0 24 24" class="line" style="stroke-width:3"><path d="M6 6l12 12M18 6 6 18"/></svg>`,
    info: `<svg viewBox="0 0 24 24" class="line"><circle cx="12" cy="12" r="9.5"/><path d="M12 11v6M12 7.2v.1"/></svg>`,
    message: `<svg viewBox="0 0 24 24"><path d="M12 2.8C6.2 2.8 1.6 6.6 1.6 11.3c0 2.6 1.4 4.9 3.6 6.5-.2 1.4-.9 2.6-1.7 3.5-.2.2 0 .6.3.5 1.9-.2 3.7-.9 5-1.9 1 .3 2 .4 3.2.4 5.8 0 10.4-3.8 10.4-8.5S17.8 2.8 12 2.8Z"/></svg>`,
    bubbles: `<svg viewBox="0 0 24 24" class="line" style="stroke-width:1.3"><path d="M8.5 4C4.9 4 2 6.3 2 9.2c0 1.6.9 3 2.3 4-.1.8-.5 1.6-1 2.2 1.2-.1 2.3-.5 3.1-1.1.6.2 1.3.3 2.1.3 3.6 0 6.5-2.3 6.5-5.2S12.1 4 8.5 4Z"/><path d="M17.6 9.1c2.5.5 4.4 2.3 4.4 4.5 0 1.3-.7 2.5-1.8 3.3.1.7.4 1.3.8 1.8-1-.1-1.9-.4-2.6-.9-.5.1-1 .2-1.6.2-1.9 0-3.6-.8-4.6-2"/></svg>`,
    bubble: `<svg viewBox="0 0 24 24" class="line thread"><path d="M12 3.5c-5 0-9 3.3-9 7.5 0 2.2 1.2 4.3 3 5.6-.2 1.2-.8 2.3-1.5 3 1.7-.2 3.2-.8 4.3-1.6.9.2 1.9.3 3.2.3 5 0 9-3.3 9-7.3s-5-7.5-10-7.5Z"/></svg>`,
    clock: `<svg viewBox="0 0 24 24"><path fill-rule="evenodd" d="M12 2a10 10 0 1 0 0 20 10 10 0 0 0 0-20Zm1 4.8a1 1 0 1 0-2 0V12c0 .3.1.6.3.8l3.1 3a1 1 0 1 0 1.4-1.4L13 11.6V6.8Z"/></svg>`,
    grid: `<svg viewBox="0 0 24 24"><g><circle cx="5.5" cy="4.5" r="2.6"/><circle cx="12" cy="4.5" r="2.6"/><circle cx="18.5" cy="4.5" r="2.6"/><circle cx="5.5" cy="11" r="2.6"/><circle cx="12" cy="11" r="2.6"/><circle cx="18.5" cy="11" r="2.6"/><circle cx="5.5" cy="17.5" r="2.6"/><circle cx="12" cy="17.5" r="2.6"/><circle cx="18.5" cy="17.5" r="2.6"/></g></svg>`,
    person: `<svg viewBox="0 0 24 24"><path fill-rule="evenodd" d="M12 2a10 10 0 1 0 0 20 10 10 0 0 0 0-20Zm0 4.2a3.5 3.5 0 1 1 0 7 3.5 3.5 0 0 1 0-7Zm0 13.8c-2.4 0-4.6-1.1-6-2.8 1.2-1.6 3.5-2.6 6-2.6s4.8 1 6 2.6a7.9 7.9 0 0 1-6 2.8Z"/></svg>`,
    personFill: `<svg viewBox="0 0 24 24"><circle cx="12" cy="7.5" r="4.5"/><path d="M3.5 20.5c0-4 3.8-6.5 8.5-6.5s8.5 2.5 8.5 6.5c0 .6-.4 1-1 1h-15c-.6 0-1-.4-1-1Z"/></svg>`,
    personPlus: `<svg viewBox="0 0 24 24" class="line" style="stroke-width:1.3"><circle cx="11" cy="12" r="9.5"/><circle cx="11" cy="9.5" r="3.2"/><path d="M5 18.5c1.3-2.2 3.4-3.2 6-3.2s4.700 1 6 3.200M19 3v5M16.500 5.500h5"/></svg>`,
    tape: `<svg viewBox="0 0 24 24" class="line" style="stroke-width:2"><circle cx="6.500" cy="12" r="4"/><circle cx="17.500" cy="12" r="4"/><path d="M6.500 16h11"/></svg>`,
    phoneFill: `<svg viewBox="0 0 24 24"><path d="M6.600 2.700c.7-.3 1.500 0 1.900.7l1.800 3.200c.3.600.2 1.400-.3 1.900L8.600 9.900c-.3.300-.4.800-.2 1.200.9 1.800 2.400 3.300 4.300 4.300.4.200.900.100 1.200-.2l1.400-1.400c.5-.5 1.300-.6 1.900-.3l3.200 1.800c.7.400 1 1.200.7 1.900-.7 1.900-2.500 3.300-4.500 3.300C9.900 20.500 3.500 14 3.500 7.200c0-2 1.300-3.800 3.100-4.500Z"/></svg>`,
    phoneDown: `<svg viewBox="0 0 24 24"><path d="M12 8c-3.500 0-6.900 1-9.400 2.900-.8.600-1.100 1.600-.8 2.500l.5 1.400c.3.700 1 1.100 1.800 1l2.700-.5c.7-.1 1.200-.7 1.300-1.400l.1-1.700c.1-.4.400-.7.800-.8 1.600-.3 3.200-.3 4.800 0 .4.100.7.400.8.800l.1 1.700c.1.700.6 1.300 1.300 1.400l2.700.5c.8.100 1.500-.3 1.800-1l.5-1.400c.3-.9 0-1.900-.8-2.500C18.900 9 15.500 8 12 8Z"/></svg>`,
    phoneIn: `<svg viewBox="0 0 24 24" class="line"><path d="M14.500 3.500 8.500 9.500M8.500 5v4.500H13"/><path d="M6.300 3.500c.5-.2 1 0 1.300.5l1.300 2.300c.2.400.1.900-.2 1.200l-1 1c-.2.200-.3.500-.1.800.7 1.300 2.700 3.600 5.300 4.900.3.100.6.100.8-.1l1-1c.3-.3.800-.4 1.200-.2l2.300 1.300c.5.300.7.800.5 1.300-.5 1.300-1.800 2.300-3.200 2.300C9.700 17.800 3.800 10.700 3.800 6.700c0-1.400 1.200-2.700 2.500-3.200Z" transform="translate(1 2)"/></svg>`,
    phoneOut: `<svg viewBox="0 0 24 24" class="line"><path d="M9.500 9.500 15.500 3.500M11 3.500h4.500V8"/><path d="M6.300 3.500c.5-.2 1 0 1.300.5l1.300 2.300c.2.400.1.900-.2 1.200l-1 1c-.2.200-.3.500-.1.800.7 1.300 2.700 3.600 5.300 4.900.3.100.6.100.8-.1l1-1c.3-.3.800-.4 1.200-.2l2.300 1.300c.5.300.7.800.5 1.300-.5 1.300-1.800 2.300-3.200 2.300C9.700 17.800 3.800 10.700 3.800 6.700c0-1.400 1.200-2.700 2.500-3.200Z" transform="translate(1 2)"/></svg>`,
    del: `<svg viewBox="0 0 24 24" class="line"><path d="M9 5h10a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H9l-6-7 6-7Z"/><path d="m12 9.500 5 5M17 9.500l-5 5"/></svg>`,
    send: `<svg viewBox="0 0 24 24"><path fill-rule="evenodd" d="M12 1.500a10.500 10.500 0 1 0 0 21 10.500 10.500 0 0 0 0-21Zm.8 15.700a.8.800 0 1 1-1.600 0V9l-3 3a.8.800 0 1 1-1.100-1.100l4.300-4.400c.3-.3.800-.3 1.100 0l4.300 4.400a.8.800 0 0 1-1.100 1.100l-3-3v8.200Z"/></svg>`,
    mic: `<svg viewBox="0 0 24 24"><rect x="8.500" y="2.500" width="7" height="12" rx="3.500"/><path d="M5 11.500a7 7 0 0 0 14 0" fill="none" stroke="currentColor" stroke-width="1.800" stroke-linecap="round"/><path d="M12 18.500v3" stroke="currentColor" stroke-width="1.800" stroke-linecap="round"/></svg>`,
    micOff: `<svg viewBox="0 0 24 24"><rect x="8.500" y="2.500" width="7" height="12" rx="3.500"/><path d="M5 11.500a7 7 0 0 0 14 0M12 18.500v3M4 3l16 18" fill="none" stroke="currentColor" stroke-width="1.800" stroke-linecap="round"/></svg>`,
    play: `<svg viewBox="0 0 24 24"><path d="M6 3.800c0-.9 1-1.500 1.800-1l13 8.200c.7.400.7 1.500 0 1.900l-13 8.200c-.8.500-1.800-.1-1.800-1V3.800Z"/></svg>`,
    pause: `<svg viewBox="0 0 24 24"><rect x="5" y="3" width="5" height="18" rx="1.200"/><rect x="14" y="3" width="5" height="18" rx="1.200"/></svg>`,
    download: `<svg viewBox="0 0 24 24" class="line"><path d="M12 3v12M7.500 10.500 12 15l4.500-4.500M4.500 16.500V19a2 2 0 0 0 2 2h11a2 2 0 0 0 2-2v-2.500"/></svg>`,
    trash: `<svg viewBox="0 0 24 24" class="line"><path d="M4 6.500h16M9.500 6V4.500a1 1 0 0 1 1-1h3a1 1 0 0 1 1 1V6M6.500 6.500l.8 13a1.500 1.500 0 0 0 1.500 1.500h6.400a1.500 1.500 0 0 0 1.500-1.500l.8-13M10 10.500v6.500M14 10.500v6.500"/></svg>`,
    eye: `<svg viewBox="0 0 24 24" class="line"><path d="M2 12s3.600-7 10-7 10 7 10 7-3.600 7-10 7-10-7-10-7Z"/><circle cx="12" cy="12" r="3"/></svg>`,
    eyeOff: `<svg viewBox="0 0 24 24" class="line"><path d="M3 3l18 18M10.600 5.100c.5-.1 1-.1 1.400-.1 6.400 0 10 7 10 7a18 18 0 0 1-3.300 4.200M6.300 6.300A17.600 17.600 0 0 0 2 12s3.600 7 10 7c1.800 0 3.400-.5 4.800-1.300M9.900 9.900a3 3 0 0 0 4.200 4.200"/></svg>`,
    antenna: `<svg viewBox="0 0 24 24" class="line"><circle cx="12" cy="11" r="1.800"/><path d="M12 13v8M8 7.500a5 5 0 0 0 0 7M16 7.500a5 5 0 0 1 0 7M5 4.500a9 9 0 0 0 0 13M19 4.500a9 9 0 0 1 0 13"/></svg>`,
    server: `<svg viewBox="0 0 24 24" class="line"><rect x="3" y="4" width="18" height="6.500" rx="1.500"/><rect x="3" y="13.500" width="18" height="6.500" rx="1.500"/><path d="M7 7.200v.1M7 16.700v.1"/></svg>`,
    arrows: `<svg viewBox="0 0 24 24" class="line" style="font-size:11px;color:var(--secondary)"><path d="M3 8h17M16 4l4 4-4 4M21 16H4M8 12l-4 4 4 4"/></svg>`,
    fail: `<svg viewBox="0 0 24 24" style="font-size:13px;color:var(--red)"><path fill-rule="evenodd" d="M12 2a10 10 0 1 0 0 20 10 10 0 0 0 0-20Zm-3.300 5.300 3.300 3.300 3.300-3.300 1.400 1.400-3.300 3.300 3.300 3.300-1.400 1.400-3.300-3.300-3.300 3.300-1.400-1.400 3.300-3.300-3.300-3.300 1.400-1.400Z"/></svg>`,
    bell: `<svg viewBox="0 0 24 24" class="line"><path d="M18 9a6 6 0 1 0-12 0c0 7-3 8-3 8h18s-3-1-3-8ZM13.700 20a2 2 0 0 1-3.400 0"/></svg>`,
  };

  // ------------------------------------------------------------ 状态

  const S = {
    token: sessionStorage.getItem("xdv_web_token") || "",
    email: "",
    role: "",
    deletionPurgeAt: null,
    messages: [],
    calls: [],
    contacts: [],
    devices: [],
    recordings: [],
    prefs: null,
    voiceNotice: "",
    linkDown: false,
    web: null,
    voiceError: "",
    activeDevice: null,      // null = 全部 SIM；和 App 一样全局只有这一个选择
    tab: "messages",
    callScope: "all",
    dial: "",
    uas: {},
    session: null,
    callPhase: "idle",
    callStartedAt: 0,
    watchdog: null,
    remoteNumber: "",
    startedAt: 0,
    timer: null,
    mediaTimer: null,
    muted: false,
    refreshTimer: null,
    pollTimer: null,
    seenMessages: null,
    unread: 0,
    callCursor: 0,
    callsLoaded: false,
    announcedCalls: new Set(),
    missed: 0,
    openKey: "",
    openVoice: "",
    drafts: new Map(),       // 每段会话的待发正文和稳定的请求 id
    voiceBlobs: new Map(),
    playingId: "",
  };

  const TABS = [
    { id: "messages", label: "短信", icon: "message" },
    { id: "calls", label: "通话", icon: "clock" },
    { id: "dial", label: "拨号", icon: "grid" },
    { id: "contacts", label: "通讯录", icon: "person" },
    { id: "voice", label: "语音", icon: "tape" },
  ];

  const COUNTRIES = {
    "302": ["加拿大", "1"], "310": ["美国", "1"], "311": ["美国", "1"], "312": ["美国", "1"], "313": ["美国", "1"],
    "314": ["美国", "1"], "315": ["美国", "1"], "316": ["美国", "1"], "460": ["中国大陆", "86"], "461": ["中国大陆", "86"],
    "454": ["中国香港", "852"], "455": ["中国澳门", "853"], "466": ["中国台湾", "886"], "440": ["日本", "81"], "441": ["日本", "81"],
    "450": ["韩国", "82"], "525": ["新加坡", "65"], "502": ["马来西亚", "60"], "520": ["泰国", "66"], "510": ["印度尼西亚", "62"],
    "515": ["菲律宾", "63"], "452": ["越南", "84"], "404": ["印度", "91"], "405": ["印度", "91"], "208": ["法国", "33"],
    "262": ["德国", "49"], "234": ["英国", "44"], "235": ["英国", "44"], "505": ["澳大利亚", "61"], "530": ["新西兰", "64"],
  };
  const BADGE_COLORS = ["#007aff", "#34c759", "#ff9500", "#af52de", "#30b0c7", "#ff2d55", "#5856d6", "#00c7be"];
  const CHANNELS = [
    { id: "serverchan", title: "微信（Server酱）", hint: "在 Server酱 网站用微信登录，复制 SendKey。", fields: [["send_key", "SendKey", true]] },
    { id: "wecom", title: "企业微信", hint: "在企业微信群里添加群机器人，复制它的 Webhook 地址。", fields: [["webhook", "Webhook 地址", true]] },
    { id: "feishu", title: "飞书", hint: "在飞书群里添加自定义机器人，复制 Webhook。开启签名校验时再填密钥。", fields: [["webhook", "Webhook 地址", true], ["secret", "签名密钥（可选）", true]] },
    { id: "dingtalk", title: "钉钉", hint: "在钉钉群里添加自定义机器人，复制 Webhook。安全设置选加签时再填密钥。", fields: [["webhook", "Webhook 地址", true], ["secret", "签名密钥（可选）", true]] },
    { id: "email", title: "邮箱", hint: "QQ、163 等邮箱要填“授权码”，不是登录密码。", fields: [["host", "SMTP 服务器", false], ["port", "SMTP 端口（465 或 587）", false], ["username", "邮箱账号", false], ["password", "授权码", true], ["mail_from", "发件邮箱", false], ["mail_to", "收件邮箱", false]] },
    { id: "custom", title: "自定义 POST", hint: "把消息发到你自己的 HTTPS 地址。内容模板是 JSON。", fields: [["url", "HTTPS 地址", true], ["body", "内容模板（可选）", false]] },
  ];

  // ------------------------------------------------------------ 工具

  const esc = (value) => String(value == null ? "" : value)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  const digitsOf = (value) => String(value || "").replace(/\D/g, "");
  const pad2 = (n) => String(n).padStart(2, "0");
  const newId = () => (crypto.randomUUID ? crypto.randomUUID()
    : "10000000-1000-4000-8000-100000000000".replace(/[018]/g, (c) =>
      (c ^ (crypto.getRandomValues(new Uint8Array(1))[0] & (15 >> (c / 4)))).toString(16)));
  function store(key, value) {
    try { if (value === null) localStorage.removeItem(key); else localStorage.setItem(key, value); } catch (_) {}
  }
  function recall(key) {
    try { return localStorage.getItem(key); } catch (_) { return null; }
  }

  // App 的 listStamp：今天只显示时刻，其余显示日期。
  function listStamp(value) {
    const date = value ? new Date(value) : null;
    if (!date || Number.isNaN(date.getTime())) return "";
    if (date.toDateString() === new Date().toDateString()) return `${pad2(date.getHours())}:${pad2(date.getMinutes())}`;
    return `${date.getFullYear()}/${date.getMonth() + 1}/${date.getDate()}`;
  }
  function fullStamp(date) {
    if (!date || Number.isNaN(date.getTime())) return "";
    return `${date.getFullYear()}年${date.getMonth() + 1}月${date.getDate()}日 ${pad2(date.getHours())}:${pad2(date.getMinutes())}`;
  }
  function prettyPhone(raw) {
    const text = String(raw || "");
    const digits = digitsOf(text);
    if (text.startsWith("+1") && digits.length === 11) return `+1 (${digits.slice(1, 4)}) ${digits.slice(4, 7)}-${digits.slice(7)}`;
    return text;
  }
  function stripDevicePrefix(raw) {
    const text = String(raw || "");
    const plus = text.indexOf("+");
    return plus > 0 && /^[0-9]+$/.test(text.slice(0, plus)) ? text.slice(plus) : text;
  }
  function deviceMcc(id) {
    const device = S.devices.find((item) => item.id === id);
    return device ? String(device.mcc || "") : "";
  }
  // 和 App 的 DialPlan.display 相同：去设备前缀、00 换 +、大陆卡显示国内写法。
  function displayNumber(raw, deviceId) {
    let value = stripDevicePrefix(raw).trim();
    if (value.startsWith("00") && value.length > 9 && /^[0-9]+$/.test(value)) value = "+" + value.slice(2);
    const country = COUNTRIES[deviceMcc(deviceId)];
    if (country && country[1] === "86" && /^\+86[1-9][0-9]{4,14}$/.test(value)) value = value.slice(3);
    return value;
  }
  function contactName(number) {
    const digits = digitsOf(number);
    const found = S.contacts.find((item) => item.number === number)
      || (digits ? S.contacts.find((item) => digitsOf(item.number) === digits) : null);
    return found ? found.name : "";
  }
  const nameOf = (number, deviceId) => contactName(number) || displayNumber(number, deviceId) || "未知号码";
  const initial = (text) => (Array.from(String(text || "").trim())[0] || "#").toUpperCase();

  function simBadge(deviceId) {
    if (!deviceId || deviceId < 1) return "";
    const device = S.devices.find((item) => item.id === deviceId);
    const name = (device && device.name) || `SIM${deviceId}`;
    const color = BADGE_COLORS[(deviceId - 1) % BADGE_COLORS.length];
    return `<span class="sim-badge" style="--tint:${color}">${esc(name)}</span>`;
  }
  // 和 App 的 DeviceInfo.connected 一样：心跳在线，并且已注册到选中的线路（老脚本没上报时只看在线）。
  const isConnected = (device) => Boolean(device && device.online && device.route_ready !== false);
  function hasCap(device, cap) {
    const caps = (device && device.capabilities) || [];
    return Array.isArray(caps) ? caps.includes(cap) : String(caps).includes(cap);
  }
  const voiceDevices = () => S.devices.filter((device) => hasCap(device, "voice"));
  const smsDevices = () => S.devices.filter((device) => hasCap(device, "sms"));
  const currentDevice = () => S.devices.find((d) => d.id === S.activeDevice)
    || S.devices.find((d) => d.is_default) || S.devices[0] || null;
  const dialDevice = () => voiceDevices().find((d) => d.id === S.activeDevice) || voiceDevices()[0] || null;
  const smsDevice = () => smsDevices().find((d) => d.id === S.activeDevice) || smsDevices()[0] || null;
  const inFilter = (deviceId) => S.activeDevice === null || deviceId == null || deviceId === S.activeDevice;

  function toast(message, timeout = 3200) {
    const node = $("toast");
    node.textContent = message;
    node.hidden = false;
    clearTimeout(toast.timer);
    toast.timer = setTimeout(() => { node.hidden = true; }, timeout);
  }

  function setActiveDevice(id) {
    S.activeDevice = id;
    store("xdv_web_device", id === null ? null : String(id));
    if (!visibleTabs().includes(S.tab)) S.tab = visibleTabs()[0];
    renderAll();
    if (S.openKey) closeDetail();
  }

  // ------------------------------------------------------------ 弹窗

  function alertBox({ title, message = "", buttons = [{ label: "好", value: true, strong: true }], input = null }) {
    return new Promise((resolve) => {
      const layer = $("alert-layer");
      layer.innerHTML = `<div class="alert" role="alertdialog" aria-modal="true">
        <div class="alert-text"><strong>${esc(title)}</strong>${message ? `<span>${esc(message)}</span>` : ""}
          ${input ? `<input id="alert-input" type="${input.type || "text"}" value="${esc(input.value || "")}" placeholder="${esc(input.placeholder || "")}">` : ""}
        </div>
        <div class="alert-buttons">${buttons.map((button, index) =>
          `<button type="button" data-index="${index}" class="${button.strong ? "strong" : ""} ${button.danger ? "danger" : ""}">${esc(button.label)}</button>`).join("")}</div>
      </div>`;
      layer.hidden = false;
      const field = $("alert-input");
      if (field) { field.focus(); field.select(); }
      layer.querySelector(".alert-buttons").onclick = (event) => {
        const target = event.target.closest("button");
        if (!target) return;
        const button = buttons[Number(target.dataset.index)];
        const typed = field ? field.value : undefined;
        layer.hidden = true;
        layer.innerHTML = "";
        resolve(input && button.value ? typed : button.value);
      };
    });
  }
  const confirmBox = (title, message, label = "继续", danger = false) => alertBox({
    title, message,
    buttons: [{ label: "取消", value: false }, { label, value: true, strong: !danger, danger }],
  });

  function openMenu(anchor, items) {
    const layer = $("menu-layer");
    layer.innerHTML = `<div class="menu" role="menu">${items.map((item, index) =>
      `<button type="button" data-index="${index}">${item.checked ? ICON.check : '<span class="no-check"></span>'}<span>${esc(item.label)}</span></button>`).join("")}</div>`;
    layer.hidden = false;
    const menu = layer.firstChild;
    const box = anchor.getBoundingClientRect();
    const left = Math.max(16, Math.min(box.left + box.width / 2 - menu.offsetWidth / 2, innerWidth - menu.offsetWidth - 16));
    menu.style.left = left + "px";
    menu.style.top = Math.min(box.bottom + 6, innerHeight - menu.offsetHeight - 16) + "px";
    layer.onclick = (event) => {
      const target = event.target.closest("button");
      layer.hidden = true;
      if (target) items[Number(target.dataset.index)].onPick();
    };
  }

  const sheets = [];
  function openSheet({ title, left = "关闭", right = null, onRight = null, render, flush = false, roundClose = false, onClose = null }) {
    const back = document.createElement("div");
    back.className = "sheet-back";
    back.innerHTML = `<div class="sheet" role="dialog" aria-modal="true">
      <div class="sheet-nav">
        ${roundClose ? "<span></span>" : `<button type="button" data-role="left">${esc(left)}</button>`}
        <strong>${esc(title)}</strong>
        ${roundClose ? `<button type="button" class="close-round" data-role="left" aria-label="关闭">${ICON.xmark}</button>`
          : right ? `<button type="button" class="right" data-role="right">${esc(right)}</button>` : "<span></span>"}
      </div>
      <div class="sheet-body ${flush ? "flush" : ""}"></div>
    </div>`;
    $("sheets").append(back);
    const sheet = {
      node: back,
      body: back.querySelector(".sheet-body"),
      rightButton: back.querySelector('[data-role="right"]'),
      close() {
        back.remove();
        const index = sheets.indexOf(sheet);
        if (index >= 0) sheets.splice(index, 1);
        if (onClose) onClose();
      },
      render() { render(sheet.body, sheet); },
    };
    sheets.push(sheet);
    back.querySelector('[data-role="left"]').onclick = sheet.close;
    if (sheet.rightButton && onRight) sheet.rightButton.onclick = () => onRight(sheet);
    sheet.render();
    return sheet;
  }

  // ------------------------------------------------------------ 接口

  async function api(path, options = {}) {
    const headers = Object.assign({ Authorization: "Bearer " + S.token }, options.headers || {});
    if (options.body) headers["Content-Type"] = "application/json";
    let response;
    try {
      response = await fetch(path, Object.assign({}, options, { headers }));
    } catch (_) {
      S.linkDown = true;
      throw new Error("网络不可用，请稍后再试");
    }
    S.linkDown = false;
    let data = null;
    try { data = await response.json(); } catch (_) { data = null; }
    if (response.status === 401 && path !== "/v1/auth/login" && path !== "/v1/auth/register") {
      logout();
      throw new Error("登录已过期，请重新登录");
    }
    if (!response.ok) throw new Error((data && data.error) || `请求失败（${response.status}）`);
    return data;
  }
  const post = (path, body = {}) => api(path, { method: "POST", body: JSON.stringify(body) });

  // ------------------------------------------------------------ 登录

  const login = { register: false, show: false };
  function renderLogin() {
    const view = $("login-view");
    const reg = login.register;
    view.innerHTML = `<div class="login-inner">
      <div class="login-title">${reg ? "创建账户" : "登录"}</div>
      <div class="login-brand"><img src="brandmark.png" alt=""><strong>SimVoice</strong></div>
      <div style="height:16px"></div>
      <div class="segment"><button type="button" data-mode="login" class="${reg ? "" : "on"}">登录</button><button type="button" data-mode="register" class="${reg ? "on" : ""}">注册</button></div>
      <form id="login-form" autocomplete="on">
        <div class="section">
          <div class="section-head">账户</div>
          <div class="group" style="background:var(--secondary-bg)">
            <label class="cell"><input id="email" type="email" inputmode="email" autocomplete="username" autocapitalize="none" spellcheck="false" placeholder="邮箱" required></label>
            <div class="cell"><input id="password" type="${login.show ? "text" : "password"}" autocomplete="${reg ? "new-password" : "current-password"}" placeholder="密码" required><button type="button" id="toggle-password" style="font-size:20px;color:var(--secondary)" aria-label="显示密码">${login.show ? ICON.eyeOff : ICON.eye}</button></div>
            ${reg ? `<label class="cell"><input id="confirm" type="password" autocomplete="new-password" placeholder="确认密码" required></label>` : ""}
          </div>
          ${reg ? '<div class="section-foot">密码至少 8 位</div>' : ""}
        </div>
        <div class="section" id="login-error-wrap" hidden><div class="group" style="background:var(--secondary-bg)"><div class="err-cell" id="login-error"></div></div></div>
        <div class="section"><div class="group" style="background:var(--secondary-bg)"><button id="login-btn" class="cell btn center" type="submit">${reg ? "注册" : "登录"}</button></div></div>
        <div class="section"><div class="group" style="background:var(--secondary-bg)"><div class="note-cell">忘记密码？请联系开通账号的管理员重置。</div></div></div>
      </form>
    </div>`;
    view.querySelector(".segment").onclick = (event) => {
      const button = event.target.closest("button");
      if (!button) return;
      const email = $("email").value;
      login.register = button.dataset.mode === "register";
      renderLogin();
      $("email").value = email;
    };
    $("toggle-password").onclick = () => {
      login.show = !login.show;
      $("password").type = login.show ? "text" : "password";
      $("toggle-password").innerHTML = login.show ? ICON.eyeOff : ICON.eye;
    };
    $("login-form").onsubmit = submitLogin;
  }

  async function submitLogin(event) {
    event.preventDefault();
    const email = $("email").value.trim();
    const password = $("password").value;
    const showError = (text) => { $("login-error").textContent = text; $("login-error-wrap").hidden = false; };
    $("login-error-wrap").hidden = true;
    if (!email || !password) return;
    if (login.register && password !== $("confirm").value) { showError("两次输入的密码不一致"); return; }
    const button = $("login-btn");
    button.disabled = true;
    try {
      const data = await post(login.register ? "/v1/auth/register" : "/v1/auth/login", { email, password });
      S.token = data.token;
      sessionStorage.setItem("xdv_web_token", S.token);
      S.email = data.email || email;
      await boot();
    } catch (error) {
      showError(error.message || "登录失败");
      if ($("password")) $("password").value = "";
    } finally {
      button.disabled = false;
    }
  }

  function showLogin() {
    $("shell").hidden = true;
    $("login-view").hidden = false;
    renderLogin();
    document.title = "SimVoice";
  }

  function logout() {
    stopSIP();
    clearInterval(S.refreshTimer);
    clearInterval(S.pollTimer);
    S.refreshTimer = null;
    S.pollTimer = null;
    while (sheets.length) sheets[sheets.length - 1].close();
    closeDetail();
    stopVoice();
    for (const url of S.voiceBlobs.values()) URL.revokeObjectURL(url);
    S.voiceBlobs.clear();
    Object.assign(S, {
      token: "", email: "", role: "", messages: [], calls: [], contacts: [], devices: [], recordings: [], prefs: null,
      web: null, seenMessages: null, unread: 0, callCursor: 0, callsLoaded: false, announcedCalls: new Set(), missed: 0,
      openKey: "", openVoice: "", deletionPurgeAt: null, tab: "messages", dial: "",
    });
    S.drafts.clear();
    sessionStorage.removeItem("xdv_web_token");
    showLogin();
  }

  // ------------------------------------------------------------ 启动和轮询

  async function boot() {
    $("login-view").hidden = true;
    $("shell").hidden = false;
    const saved = recall("xdv_web_device");
    S.activeDevice = saved ? Number(saved) || null : null;

    const [me, messages, , contacts, devices, prefs, recordings] = await Promise.allSettled([
      api("/v1/auth/me"),
      api("/v1/messages"),
      loadCalls(),
      api("/v1/contacts"),
      api("/v1/devices"),
      api("/v1/settings"),
      api("/v1/recordings"),
    ]);
    if (!S.token) return;   // 会话已失效：api() 已经切回登录页

    if (me.status === "fulfilled") {
      S.email = me.value.email || S.email;
      S.role = me.value.role || "";
      S.deletionPurgeAt = me.value.deletion_purge_at || null;
    }
    if (messages.status === "fulfilled") ingestMessages(messages.value || []);
    if (contacts.status === "fulfilled") S.contacts = contacts.value.items || [];
    if (devices.status === "fulfilled") S.devices = devices.value.items || [];
    if (prefs.status === "fulfilled") S.prefs = prefs.value;
    if (recordings.status === "fulfilled") S.recordings = recordings.value || [];
    if (S.activeDevice !== null && !S.devices.some((d) => d.id === S.activeDevice)) S.activeDevice = null;

    if (!visibleTabs().includes(S.tab)) S.tab = visibleTabs()[0];
    renderAll();

    try {
      const account = await api("/v1/voice/account");
      S.web = account.web || null;
      if (!S.web) S.voiceError = "网页通话分机已用完，请联系管理员";
    } catch (error) {
      S.voiceError = error.message || "网页通话未开通";
    }
    connectSIP();

    clearInterval(S.refreshTimer);
    S.refreshTimer = setInterval(refreshSlow, 30000);
    clearInterval(S.pollTimer);
    S.pollTimer = setInterval(pollFast, POLL_MS);
  }

  async function pollFast() {
    if (!S.token) return;
    try {
      const [messages, callsChanged] = await Promise.all([api("/v1/messages"), loadCalls()]);
      if (ingestMessages(messages || [])) {
        renderMessages();
        refreshConversation();
      }
      if (callsChanged) renderCalls();
    } catch (_) {
      // 网络抖动时下一轮再试。
    }
  }

  async function refreshSlow() {
    if (!S.token || document.hidden) return;
    try {
      const [devices, recordings, contacts] = await Promise.all([
        api("/v1/devices"), api("/v1/recordings").catch(() => S.recordings), api("/v1/contacts"),
      ]);
      S.devices = devices.items || S.devices;
      S.recordings = recordings || [];
      S.contacts = contacts.items || S.contacts;
      renderLists();
      renderNav();
      if (S.openVoice) renderVoiceDetail();
      const top = sheets[sheets.length - 1];
      if (top && top.autoRefresh && !top.node.contains(document.activeElement)) top.render();
    } catch (_) {
      // 同上。
    }
  }

  // 翻到最新为止：/v1/calls 每次最多返回最早的 200 条。同一通电话多条事件只留最新状态。
  async function loadCalls() {
    const latest = new Map(S.calls.map((call) => [call.id, call]));
    const events = [];
    for (let page = 0; page < 50; page += 1) {
      const data = await api(`/v1/calls?after=${S.callCursor}`);
      for (const call of (data.items || [])) { latest.set(call.id, call); events.push(call); }
      S.callCursor = data.cursor != null ? data.cursor : S.callCursor;
      if (!data.more) break;
    }
    S.calls = [...latest.values()];
    const baseline = !S.callsLoaded;
    S.callsLoaded = true;
    if (baseline) {
      for (const call of S.calls) if (call.state === "missed") S.announcedCalls.add(call.id + ":missed");
    } else {
      for (const call of events) announceCall(call);
    }
    return events.length > 0;
  }

  function announceCall(call) {
    if (call.direction !== "incoming") return;
    const key = `${call.id}:${call.state}`;
    if (S.announcedCalls.has(key)) return;
    S.announcedCalls.add(key);
    const muted = Boolean(call.quiet);
    const name = nameOf(call.number, call.device_id);
    if (call.state === "ringing" && S.callPhase === "idle") {
      if (muted) return;   // 静音 / 关机时段：不弹、不推送
      toast(`来电 · ${name}`, 8000);
      if (!pageIsWatched()) showNotification("来电", name, "call-" + call.id);
    } else if (call.state === "missed") {
      if (!(pageIsWatched() && S.tab === "calls")) S.missed += 1;
      updateBadges();
      if (muted) return;
      toast(`未接来电 · ${name}`, 6000);
      if (!pageIsWatched()) showNotification("未接来电", name, "call-" + call.id, () => selectTab("calls"));
    }
  }

  function messageKey(message) {
    return String(message.id != null ? message.id : `${message.number}|${message.created_at}|${message.body}`);
  }

  // 第一次加载只建立基线；之后只提醒收到的短信，不提醒自己发的。
  function ingestMessages(list) {
    const items = Array.isArray(list) ? list : [];
    const baseline = S.seenMessages === null;
    if (baseline) S.seenMessages = new Set();
    const fresh = [];
    let changed = baseline || items.length !== S.messages.length;
    const before = new Map(S.messages.map((m) => [messageKey(m), m.status]));
    for (const message of items) {
      const key = messageKey(message);
      if (before.has(key) && before.get(key) !== message.status) changed = true;
      if (S.seenMessages.has(key)) continue;
      S.seenMessages.add(key);
      changed = true;
      if (!baseline && message.direction !== "outbound") fresh.push(message);
    }
    S.messages = items;
    if (fresh.length) announceMessages(fresh);
    return changed;
  }

  const pageIsWatched = () => !document.hidden && document.hasFocus();

  function announceMessages(list) {
    const latest = list.reduce((a, b) => (new Date(b.created_at) > new Date(a.created_at) ? b : a));
    const name = nameOf(latest.number, latest.device_id);
    const preview = String(latest.body || "").replace(/\s+/g, " ").slice(0, 120);
    const reading = pageIsWatched() && S.openKey === latest.number;
    // 静音 / 关机时段收到的短信：照常计入未读，但不弹、不推送。
    const muted = list.every((message) => Boolean(message.quiet));
    if (!reading) {
      if (!(pageIsWatched() && S.tab === "messages")) S.unread += list.length;
      if (!muted) toast(list.length > 1 ? `收到 ${list.length} 条新短信` : `新短信 · ${name}：${preview}`, 6000);
    }
    updateBadges();
    if (!pageIsWatched() && !muted) {
      showNotification(list.length > 1 ? `收到 ${list.length} 条新短信` : name,
        list.length > 1 ? `${name}：${preview}` : preview,
        "sms-" + messageKey(latest),
        () => { selectTab("messages"); openConversation(latest.number); });
    }
  }

  function showNotification(title, body, tag, onClick) {
    if (!("Notification" in window) || Notification.permission !== "granted") return;
    try {
      const notice = new Notification(title, { body, tag, icon: "brandmark.png" });
      notice.onclick = () => {
        window.focus();
        notice.close();
        if (onClick) onClick();
      };
    } catch (_) {
      // 部分手机浏览器不允许页面直接发通知；页面内提示和未读数仍然有效。
    }
  }

  function clearUnreadIfSeen() {
    if (!pageIsWatched()) return;
    if (S.unread && S.tab === "messages") { S.unread = 0; updateBadges(); }
    if (S.missed && S.tab === "calls") { S.missed = 0; updateBadges(); }
  }

  function refreshTitle() {
    if (S.callPhase !== "idle") return;
    const count = S.unread + S.missed;
    document.title = (count ? `(${count}) ` : "") + "SimVoice";
  }

  function updateBadges() {
    const set = (id, count) => {
      const node = $(id);
      if (!node) return;
      node.textContent = count > 99 ? "99+" : String(count);
      node.hidden = !count;
    };
    set("badge-messages", S.unread);
    set("badge-calls", S.missed);
    refreshTitle();
  }

  // ------------------------------------------------------------ 页面框架

  // 选中的 SIM 不支持某个页签时隐藏（和 App 的 showsMessages / showsVoice 一样）。
  function visibleTabs() {
    const device = S.devices.find((d) => d.id === S.activeDevice);
    const caps = device ? device.capabilities : null;
    const showSms = !caps || hasCap(device, "sms");
    const showVoice = !caps || hasCap(device, "voice");
    return TABS.map((tab) => tab.id).filter((id) =>
      (id === "messages" ? showSms : (id === "calls" || id === "dial" || id === "voice") ? showVoice : true));
  }

  function renderTabs() {
    const visible = visibleTabs();
    $("tabbar").innerHTML = TABS.filter((tab) => visible.includes(tab.id)).map((tab) =>
      `<button type="button" data-tab="${tab.id}" class="${tab.id === S.tab ? "on" : ""}">
        ${ICON[tab.icon]}<span>${tab.label}</span>
        ${tab.id === "messages" ? '<span id="badge-messages" class="tab-badge" hidden></span>' : ""}
        ${tab.id === "calls" ? '<span id="badge-calls" class="tab-badge" hidden></span>' : ""}
      </button>`).join("");
    for (const tab of TABS) $("pane-" + tab.id).classList.toggle("active", tab.id === S.tab);
    updateBadges();
  }

  function renderNav() {
    $("gear-btn").innerHTML = ICON.gear;
    const picker = $("picker-btn");
    const action = $("action-btn");
    const dialing = S.tab === "dial";
    const pickerVisible = S.tab !== "contacts" && (dialing ? voiceDevices().length > 0 : S.devices.length > 0);
    picker.hidden = !pickerVisible;
    if (pickerVisible) {
      if (dialing) {
        const device = dialDevice();
        picker.innerHTML = `${ICON.phoneOut}<span>${esc(device ? device.name : "")}</span>${ICON.chevDown}`;
      } else {
        const device = S.devices.find((d) => d.id === S.activeDevice);
        picker.innerHTML = `${ICON.filter}<span>${esc(device ? device.name : "全部 SIM")}</span>${ICON.chevDown}`;
      }
    }
    if (S.tab === "messages") {
      action.hidden = false;
      action.innerHTML = ICON.compose;
      action.setAttribute("aria-label", "新短信");
    } else if (S.tab === "contacts") {
      action.hidden = false;
      action.innerHTML = ICON.plus;
      action.setAttribute("aria-label", "新建联系人");
    } else {
      action.hidden = true;
    }
    const split = S.tab === "messages" || S.tab === "voice";
    $("shell").classList.toggle("split", split);
    if (!S.openKey && !S.openVoice) renderDetailPlaceholder();
  }

  function renderLists() {
    renderMessages();
    renderCalls();
    renderContacts();
    renderVoiceList();
    renderDial();
  }
  function renderAll() {
    renderTabs();
    renderNav();
    renderLists();
  }

  function selectTab(tab) {
    if (!visibleTabs().includes(tab)) return;
    if (tab !== S.tab) closeDetail();
    S.tab = tab;
    renderTabs();
    renderNav();
    clearUnreadIfSeen();
    if (tab === "voice") {
      api("/v1/recordings").then((rows) => { S.recordings = rows || []; renderVoiceList(); }).catch(() => {});
    }
  }

  function closeDetail() {
    S.openKey = "";
    S.openVoice = "";
    stopVoice();
    $("detail").classList.remove("open");
    renderDetailPlaceholder();
    renderMessages();
    renderVoiceList();
  }

  function renderDetailPlaceholder() {
    const voice = S.tab === "voice";
    $("detail").innerHTML = `<div class="placeholder">
      ${voice ? ICON.tape : ICON.bubbles}
      <strong>${voice ? "选择一条语音" : "选择一条会话"}</strong>
      <span>${voice ? "左侧点一条，会在这里显示录音与转写。" : "左侧点一个号码，会在这里打开对话。"}</span>
    </div>`;
  }

  // ------------------------------------------------------------ 短信

  const filteredMessages = () => S.messages.filter((m) => inFilter(m.device_id));

  function renderMessages() {
    const notice = $("messages-notice");
    const canNotify = "Notification" in window && Notification.permission === "default";
    notice.innerHTML = canNotify
      ? `<div class="status-note"><span>开启通知后，页面在后台也能提醒新短信和来电。</span><button type="button" id="notify-allow">开启</button></div>` : "";
    if (canNotify) $("notify-allow").onclick = enableNotifications;

    const list = filteredMessages();
    const numbers = [];
    const latest = new Map();
    for (const message of list) {
      if (!latest.has(message.number)) { latest.set(message.number, message); numbers.push(message.number); }
    }
    $("messages-list").innerHTML = numbers.length ? numbers.map((number) => {
      const last = latest.get(number);
      const name = nameOf(number, last.device_id);
      const selected = S.openKey === number;
      return `<button class="list-row ${selected ? "selected" : ""}" type="button" data-number="${esc(number)}">
        <span class="avatar">${esc(initial(name))}</span>
        <span class="row-text"><span class="row-title">${esc(name)}</span><span class="row-sub">${esc(String(last.body || "").replace(/\s+/g, " "))}</span></span>
        <span class="row-meta"><time>${esc(listStamp(last.created_at))}</time>${last.quiet ? '<small class="orange">静音</small>' : ""}${simBadge(last.device_id)}</span>
      </button>`;
    }).join("") : `<div class="empty-state">${ICON.bubbles}<strong>你的短信，随时相连</strong><span>连接服务后，这里会显示 SimVoice 收到的短信。</span></div>`;
  }

  function statusText(status) {
    return {
      received: "已收到",
      queued: "排队等待设备（10分钟内有效）",
      dispatching: "设备已领取，等待结果",
      submitted: "已提交运营商 · 未确认送达",
      delivered: "已送达",
      undelivered: "未送达 · 运营商报告投递失败",
      unknown: "结果不确定 · 请核实后再决定重发",
      failed: "发送失败",
      expired: "已过期，未发送",
    }[status] || "旧测试记录 · 未发送";
  }

  function draftFor(number) {
    if (!S.drafts.has(number)) S.drafts.set(number, { body: "", id: newId() });
    return S.drafts.get(number);
  }

  function openConversation(number) {
    stopVoice();
    S.openVoice = "";
    S.openKey = number;
    const detail = $("detail");
    const draft = draftFor(number);
    detail.innerHTML = `<div class="detail-nav">
        <button type="button" class="detail-back" id="detail-back">${ICON.back}<span>短信</span></button>
        <div class="detail-title" id="conversation-title"></div>
        <button type="button" class="detail-trash" id="conversation-delete" aria-label="删除">${ICON.trash}</button>
      </div>
      <div class="bubbles" id="bubbles"></div>
      <div class="reply-bar">
        <textarea id="reply-input" class="reply-input" rows="1" placeholder="短信"></textarea>
        <button type="button" id="reply-send" class="send-btn" aria-label="发送">${ICON.send}</button>
      </div>`;
    detail.classList.add("open");
    const input = $("reply-input");
    input.value = draft.body;
    const update = () => {
      const current = draftFor(number);
      if (input.value !== current.body) { current.body = input.value; current.id = newId(); }
      input.style.height = "auto";
      input.style.height = Math.min(input.scrollHeight + 2, 104) + "px";
      $("reply-send").disabled = !input.value.trim();
    };
    input.oninput = update;
    input.onkeydown = (event) => {
      if (event.key === "Enter" && !event.shiftKey && !event.isComposing) { event.preventDefault(); $("reply-send").click(); }
    };
    update();
    $("reply-send").onclick = async () => {
      const current = draftFor(number);
      if (!current.body.trim()) return;
      const sent = await sendSms(number, current.body, current.id);
      if (sent) {
        current.body = "";
        current.id = newId();
        input.value = "";
        update();
      }
    };
    $("detail-back").onclick = closeDetail;
    $("conversation-delete").onclick = async () => {
      if (!await confirmBox("删除这段短信？", "这段会话里的短信会从服务器和本机删除，无法恢复。", "删除", true)) return;
      try {
        await post("/v1/messages/delete", S.activeDevice ? { number, device_id: S.activeDevice } : { number });
        S.messages = S.messages.filter((m) => !(m.number === number
          && (!S.activeDevice || (m.device_id || 1) === S.activeDevice)));
        closeDetail();
        renderMessages();
        toast("已删除");
      } catch (error) {
        alertBox({ title: "删除失败", message: error.message });
      }
    };
    refreshConversation(true);
    renderMessages();
  }

  function refreshConversation(force = false) {
    if (!S.openKey) return;
    const box = $("bubbles");
    if (!box) return;
    const number = S.openKey;
    const atBottom = force || box.scrollHeight - box.scrollTop - box.clientHeight < 40;
    const items = filteredMessages().filter((m) => m.number === number).slice().reverse();
    const device = items.length ? items[items.length - 1].device_id : null;
    $("conversation-title").textContent = nameOf(number, device);
    box.innerHTML = items.map((message) => {
      const out = message.direction === "outbound";
      return `<div class="bubble-row ${out ? "out" : ""}">
        <div class="bubble">${esc(message.body || "")}</div>
        ${out ? `<small>${esc(statusText(message.status))}</small>` : ""}
        <small>${message.quiet ? "静音期间 · " : ""}${esc(listStamp(message.created_at))}</small>
      </div>`;
    }).join("");
    if (atBottom) box.scrollTop = box.scrollHeight;
  }

  // 请求 id 保持不变，网络失败重试时服务器不会重复发。
  async function sendSms(number, body, id) {
    const device = smsDevice();
    try {
      const message = await post("/v1/messages", { id, number, body, device_id: device ? device.id : 1 });
      S.messages = S.messages.filter((m) => m.id !== message.id);
      S.messages.unshift(message);
      S.seenMessages.add(messageKey(message));
      renderMessages();
      refreshConversation(true);
      toast(statusText(message.status));
      return message;
    } catch (error) {
      if (!S.token) return null;
      await alertBox({ title: "提交未确认", message: `${error.message}\n请保持内容不变重试，避免重复短信。` });
      return null;
    }
  }

  function openCompose(prefill = "") {
    const state = { number: prefill, body: "", id: newId() };
    openSheet({
      title: "新短信",
      flush: true,
      roundClose: true,
      render(body, sheet) {
        const senders = smsDevices().length ? smsDevices() : S.devices;
        const senderId = (smsDevice() || currentDevice() || {}).id;
        body.innerHTML = `<div class="compose-scroll">
            <div class="pill-row"><input id="compose-number" inputmode="tel" autocomplete="off" placeholder="收件人"></div>
            <div class="pill-row"><label for="compose-sender">发件人</label>
              <select id="compose-sender">${senders.map((d) => `<option value="${d.id}" ${d.id === senderId ? "selected" : ""}>${esc(d.name)}</option>`).join("") || "<option>SimVoice</option>"}</select></div>
            <div id="compose-suggest"></div>
          </div>
          <div class="reply-hint" id="compose-hint" hidden>将通过 SimVoice 发送真实短信。结果不确定时请先核实；不会自动重发。设备离线时排队最多10分钟。</div>
          <div class="reply-bar">
            <textarea id="compose-body" class="reply-input" rows="1" placeholder="短信"></textarea>
            <button type="button" id="compose-send" class="send-btn" aria-label="发送" disabled>${ICON.send}</button>
          </div>`;
        const numberField = body.querySelector("#compose-number");
        const bodyField = body.querySelector("#compose-body");
        const send = body.querySelector("#compose-send");
        const suggest = body.querySelector("#compose-suggest");
        const hint = body.querySelector("#compose-hint");
        const paint = () => {
          const query = numberField.value.trim();
          const digits = digitsOf(query);
          const match = (number, name) => !query || (digits && digitsOf(number).includes(digits))
            || (name && name.toLowerCase().includes(query.toLowerCase()));
          const seen = new Set();
          const rows = [];
          for (const message of filteredMessages()) {
            if (seen.has(message.number)) continue;
            seen.add(message.number);
            const name = contactName(message.number);
            if (match(message.number, name)) rows.push({ number: message.number, name, thread: true });
          }
          if (query) {
            for (const contact of S.contacts) {
              if (seen.has(contact.number) || !match(contact.number, contact.name)) continue;
              seen.add(contact.number);
              rows.push({ number: contact.number, name: contact.name, thread: false });
            }
          }
          suggest.innerHTML = rows.slice(0, query ? 20 : 8).map((row) => `<button type="button" class="suggest" data-number="${esc(row.number)}" data-thread="${row.thread ? 1 : 0}">
            <span class="avatar">${esc(initial(row.name || row.number))}</span>
            <span><span>${esc(row.name || row.number)}</span>${row.name ? `<small>${esc(row.number)}</small>` : ""}</span>
            ${row.thread ? ICON.bubble : ""}
          </button>`).join("");
          send.disabled = !(numberField.value.trim() && bodyField.value.trim());
          hint.hidden = !bodyField.value;
        };
        numberField.value = state.number;
        bodyField.value = state.body;
        numberField.oninput = () => { state.number = numberField.value; paint(); };
        bodyField.oninput = () => {
          if (bodyField.value !== state.body) state.id = newId();
          state.body = bodyField.value;
          bodyField.style.height = "auto";
          bodyField.style.height = Math.min(bodyField.scrollHeight + 2, 104) + "px";
          paint();
        };
        const senderField = body.querySelector("#compose-sender");
        senderField.onchange = () => { if (Number(senderField.value)) setActiveDevice(Number(senderField.value)); };
        suggest.onclick = (event) => {
          const row = event.target.closest("[data-number]");
          if (!row) return;
          if (row.dataset.thread === "1") {
            sheet.close();
            selectTab("messages");
            openConversation(row.dataset.number);
          } else {
            state.number = row.dataset.number;
            numberField.value = state.number;
            paint();
            bodyField.focus();
          }
        };
        send.onclick = async () => {
          send.disabled = true;
          const message = await sendSms(state.number.trim(), state.body, state.id);
          if (message) {
            sheet.close();
            selectTab("messages");
            openConversation(message.number);
          } else {
            send.disabled = false;
          }
        };
        paint();
        setTimeout(() => (prefill ? bodyField : numberField).focus(), 50);
      },
    });
  }

  // ------------------------------------------------------------ 通话记录

  function callText(call) {
    if (call.state === "ringing") return call.direction === "incoming" ? "来电响铃中" : "正在呼叫";
    return { answered: "已接听", ended: "已挂断", missed: "未接来电" }[call.state] || "通话事件";
  }
  function callRows() {
    return S.calls.filter((call) => inFilter(call.device_id))
      .filter((call) => S.callScope === "all" || call.state === "missed")
      .sort((a, b) => new Date(b.created_at) - new Date(a.created_at));
  }

  function renderCalls() {
    const rows = callRows();
    $("calls-list").innerHTML = rows.length ? rows.map((call) => {
      const missed = call.state === "missed";
      const incoming = call.direction === "incoming";
      return `<div class="list-row no-avatar" data-id="${esc(call.id)}">
        <button type="button" data-action="redial" style="display:flex;align-items:center;gap:12px;flex:1;min-width:0;text-align:left">
          <span class="call-dir ${missed ? "red" : ""}">${incoming ? ICON.phoneIn : ICON.phoneOut}</span>
          <span class="row-text"><span class="row-title ${missed ? "red" : ""}">${esc(nameOf(call.number, call.device_id))}</span><span class="row-sub small">${esc(callText(call))}</span></span>
          <span class="row-meta"><time>${esc(listStamp(call.created_at))}</time>${call.quiet ? '<small class="orange">静音</small>' : ""}${simBadge(call.device_id)}</span>
        </button>
        <button type="button" class="info-btn" data-action="info" aria-label="详情">${ICON.info}</button>
      </div>`;
    }).join("") : `<div class="plain-empty">${S.callScope === "all" ? "尚无通话记录" : "没有未接来电"}</div>`;
  }

  function openCallDetail(call) {
    const display = nameOf(call.number, call.device_id);
    const number = displayNumber(call.number, call.device_id);
    openSheet({
      title: "通话详情",
      render(body, sheet) {
        const ready = sipReady();
        body.innerHTML = `<div class="section"><div class="group"><div class="account-line" style="gap:12px">
            <span class="avatar big">${esc(initial(display))}</span>
            <div><div style="font-weight:600">${esc(display)}</div><div style="color:var(--secondary);font-size:13px">${esc(number)}</div></div>
          </div></div></div>
          <div class="section"><div class="group">
            <div class="cell"><span>状态</span><span class="value">${esc(callText(call))}</span></div>
            <div class="cell"><span>时间</span><span class="value">${esc(fullStamp(new Date(call.created_at)))}</span></div>
          </div></div>
          <div class="section"><div class="group">
            <button class="cell btn" type="button" id="detail-call" ${ready ? "" : "disabled"}>通过 SIM 回拨</button>
            <button class="cell btn" type="button" id="detail-sms">发送短信</button>
            <button class="cell btn red" type="button" id="detail-delete">删除这条通话记录</button>
          </div></div>
          ${ready ? "" : '<div class="section"><div class="group"><div class="note-cell">通话还没连接，请稍后再试，或到设置里重连。</div></div></div>'}`;
        body.querySelector("#detail-call").onclick = () => { sheet.close(); startCall(stripDevicePrefix(number)); };
        body.querySelector("#detail-sms").onclick = () => { sheet.close(); openCompose(number); };
        body.querySelector("#detail-delete").onclick = async () => {
          if (!await confirmBox("删除这条通话记录？", "删除后无法恢复。", "删除", true)) return;
          try {
            await post("/v1/calls/delete", { id: call.id });
            S.calls = S.calls.filter((item) => item.id !== call.id);
            sheet.close();
            renderCalls();
            toast("已删除");
          } catch (error) {
            alertBox({ title: "删除失败", message: error.message });
          }
        };
      },
    });
  }

  // ------------------------------------------------------------ 拨号盘

  const PAD = [["1", ""], ["2", "ABC"], ["3", "DEF"], ["4", "GHI"], ["5", "JKL"], ["6", "MNO"], ["7", "PQRS"], ["8", "TUV"], ["9", "WXYZ"], ["*", ""], ["0", "+"], ["#", ""]];

  function renderDial() {
    $("dial-number").textContent = S.dial;
    $("delete-btn").classList.toggle("none", !S.dial);
  }
  function setDial(value) {
    S.dial = String(value || "").slice(0, 40);
    renderDial();
  }

  function bindDialPad() {
    $("keypad").innerHTML = PAD.map(([digit, letters]) => `<button type="button" data-key="${digit}"><b>${digit}</b><i>${letters}</i></button>`).join("");
    $("call-btn").innerHTML = ICON.phoneFill;
    $("delete-btn").innerHTML = ICON.del;
    let longPress = null;
    let suppressed = false;
    $("keypad").addEventListener("pointerdown", (event) => {
      const button = event.target.closest("[data-key]");
      suppressed = false;
      if (!button || button.dataset.key !== "0") return;
      // 长按 0 输入 +，和 App 一样。
      longPress = setTimeout(() => { suppressed = true; setDial(S.dial + "+"); }, 400);
    });
    const cancel = () => { clearTimeout(longPress); };
    $("keypad").addEventListener("pointerup", cancel);
    $("keypad").addEventListener("pointerleave", cancel);
    $("keypad").addEventListener("click", (event) => {
      const button = event.target.closest("[data-key]");
      if (!button) return;
      if (suppressed) { suppressed = false; return; }
      setDial(S.dial + button.dataset.key);
    });
    $("delete-btn").onclick = () => setDial(S.dial.slice(0, -1));
    $("call-btn").onclick = () => { if (S.dial) startCall(S.dial); };
    document.addEventListener("keydown", (event) => {
      if (S.tab !== "dial" || $("shell").hidden || S.callPhase !== "idle" || sheets.length) return;
      if (event.target.closest && event.target.closest("input,textarea,select")) return;
      if (event.metaKey || event.ctrlKey || event.altKey) return;
      if (/^[0-9*#+]$/.test(event.key)) setDial(S.dial + event.key);
      else if (event.key === "Backspace") setDial(S.dial.slice(0, -1));
      else if (event.key === "Enter" && S.dial) startCall(S.dial);
    });
  }

  function normalizeNumber(raw) {
    const trimmed = String(raw || "").trim();
    if (!trimmed) return "";
    const e164 = (value) => (/^\+[1-9][0-9]{6,14}$/.test(value) ? value : "");
    const hasPlus = trimmed.startsWith("+");
    const scanned = hasPlus ? trimmed.slice(1) : trimmed;
    if (!/^[0-9 .()\-]+$/.test(scanned)) return "";
    const digits = scanned.replace(/[^0-9]/g, "");
    if (!digits) return "";
    if (hasPlus) return e164("+" + digits);
    const device = dialDevice();
    const country = COUNTRIES[device ? String(device.mcc || "") : ""];
    if (!country) return "";
    const home = country[1];
    const idd = home === "1" ? ["011"] : (home === "61" ? ["0011", "00"] : ["00"]);
    for (const prefix of idd) {
      if (digits.startsWith(prefix) && digits.length > prefix.length + 6) {
        const value = e164("+" + digits.slice(prefix.length));
        if (value) return value;
      }
    }
    let national = digits;
    if (home === "1") {
      if (national.length === 11 && national.startsWith("1")) national = national.slice(1);
    } else if (national.startsWith("0")) {
      national = national.slice(1);
    }
    return e164("+" + home + national);
  }

  // ------------------------------------------------------------ 通讯录

  function renderContacts() {
    $("contacts-list").innerHTML = S.contacts.length ? S.contacts.map((item) => `<button class="list-row" type="button" data-number="${esc(item.number)}">
        <span class="avatar" style="flex-basis:40px;width:40px;height:40px">${esc(initial(item.name))}</span>
        <span class="row-text"><span class="row-title">${esc(item.name)}</span>${item.name !== item.number ? `<span class="row-sub">${esc(item.number)}</span>` : ""}</span>
        <span class="info-btn">${ICON.info}</span>
      </button>`).join("")
      : `<div class="empty-state">${ICON.personPlus}<strong>还没有联系人</strong><span>点右上角「+」把号码存成联系人，或先收发一条短信。</span></div>`;
  }

  function openContact(numberValue = "", nameValue = "") {
    const existing = () => S.contacts.some((item) => item.number === numberValue);
    const isExisting = existing();
    openSheet({
      title: isExisting ? "联系人" : "新建联系人",
      left: "取消",
      right: "保存",
      async onRight(sheet) {
        const name = sheet.body.querySelector("#contact-name").value.trim();
        const number = sheet.body.querySelector("#contact-number").value.trim();
        if (!name || !number) return;
        try {
          await post("/v1/contacts", { number, name });
          if (isExisting && number !== numberValue) await post("/v1/contacts", { number: numberValue, name: "" });
          await reloadContacts();
          sheet.close();
        } catch (error) {
          alertBox({ title: "保存失败", message: error.message });
        }
      },
      render(body, sheet) {
        body.innerHTML = `<div class="section"><div class="group">
            <div class="cell"><span class="avatar big" id="contact-avatar"></span><input id="contact-name" maxlength="40" placeholder="备注名"></div>
            <div class="cell"><input id="contact-number" inputmode="tel" placeholder="${isExisting ? "号码" : "号码（含 + 国家码）"}"></div>
          </div></div>
          <div id="contact-actions"></div>`;
        const nameField = body.querySelector("#contact-name");
        const numberField = body.querySelector("#contact-number");
        nameField.value = nameValue;
        numberField.value = numberValue;
        const paint = () => {
          body.querySelector("#contact-avatar").textContent = initial(nameField.value || numberField.value);
          sheet.rightButton.disabled = !(nameField.value.trim() && numberField.value.trim());
          const number = numberField.value.trim();
          const actions = body.querySelector("#contact-actions");
          actions.innerHTML = (number ? `<div class="section"><div class="group">
              <button class="cell btn" type="button" data-do="call" ${sipReady() ? "" : "disabled"}>通过 SIM 拨打</button>
              <button class="cell btn" type="button" data-do="sms">发送短信</button>
            </div></div>` : "") + (isExisting ? `<div class="section"><div class="group"><button class="cell btn red" type="button" data-do="delete">删除联系人</button></div></div>` : "");
        };
        nameField.oninput = paint;
        numberField.oninput = paint;
        body.querySelector("#contact-actions").onclick = async (event) => {
          const button = event.target.closest("[data-do]");
          if (!button) return;
          const number = numberField.value.trim();
          if (button.dataset.do === "call") { sheet.close(); startCall(number); }
          if (button.dataset.do === "sms") { sheet.close(); openCompose(number); }
          if (button.dataset.do === "delete") {
            await post("/v1/contacts", { number: numberValue, name: "" }).catch(() => {});
            await reloadContacts();
            sheet.close();
          }
        };
        paint();
      },
    });
  }

  async function reloadContacts() {
    const page = await api("/v1/contacts");
    S.contacts = page.items || [];
    renderLists();
  }

  // ------------------------------------------------------------ 语音

  const filteredRecordings = () => S.recordings.filter((row) => inFilter(row.device_id))
    .slice().sort((a, b) => b.created_at - a.created_at);
  function emptyStatus(row) {
    return { queued: "转写排队中", processing: "正在转写", done: "未识别到文字" }[row.transcript_status] || "";
  }
  const day = (seconds) => {
    const d = new Date(seconds * 1000);
    return `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}`;
  };
  const clockOf = (seconds) => {
    const d = new Date(seconds * 1000);
    return `${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
  };
  const mmss = (seconds) => {
    const value = Math.max(0, Math.round(seconds || 0));
    return `${pad2(Math.floor(value / 60))}:${pad2(value % 60)}`;
  };

  function renderVoiceList() {
    const rows = filteredRecordings();
    $("voice-list").innerHTML = rows.length ? rows.map((row) => {
      const name = nameOf(row.number, row.device_id);
      const text = row.transcript || emptyStatus(row);
      return `<button class="list-row ${S.openVoice === row.id ? "selected" : ""}" type="button" data-id="${esc(row.id)}">
        <span class="avatar">${ICON.personFill}</span>
        <span class="row-text"><span class="row-title">${esc(name)}</span>${text ? `<span class="row-sub two">${esc(text)}</span>` : ""}</span>
        <span class="row-meta voice"><time>${esc(day(row.created_at))}</time><time>${esc(clockOf(row.created_at))}</time>${simBadge(row.device_id)}</span>
      </button>`;
    }).join("") : `<div class="plain-empty">尚无语音留言</div>`;
  }

  function stopVoice() {
    voiceAudio.pause();
    voiceAudio.removeAttribute("src");
    S.playingId = "";
  }

  async function voiceBlob(row) {
    if (S.voiceBlobs.has(row.id)) return S.voiceBlobs.get(row.id);
    const response = await fetch(`/v1/recordings/${row.id}/audio`, { headers: { Authorization: "Bearer " + S.token } });
    if (!response.ok) throw new Error("读取录音失败");
    const url = URL.createObjectURL(await response.blob());
    S.voiceBlobs.set(row.id, url);
    return url;
  }

  function openVoice(id) {
    S.openKey = "";
    if (S.openVoice !== id) stopVoice();
    S.openVoice = id;
    $("detail").classList.add("open");
    renderVoiceDetail();
    renderVoiceList();
  }

  function renderVoiceDetail() {
    const row = S.recordings.find((item) => item.id === S.openVoice);
    if (!row) { closeDetail(); return; }
    const name = nameOf(row.number, row.device_id);
    const source = row.kind === "automatic" ? "服务器留言" : "通话录音";
    const date = new Date(row.created_at * 1000);
    const text = row.transcript || "";
    const playing = S.playingId === row.id && !voiceAudio.paused;
    $("detail").innerHTML = `<div class="detail-nav">
        <button type="button" class="detail-back" id="detail-back">${ICON.back}<span>语音</span></button><span></span><span></span>
      </div>
      <div class="voice-scroll">
        <div class="voice-head">
          <span class="avatar huge">${ICON.personFill}</span>
          <strong>${esc(name)}</strong>
          <span class="meta">${esc(source)} · ${esc(fullStamp(date))}</span>
          ${simBadge(row.device_id)}
        </div>
        <div class="player">
          <div class="player-line"><time id="voice-now">00:00</time><input id="voice-seek" type="range" min="0" max="1000" value="0" aria-label="进度"><time id="voice-left">-${mmss(row.duration)}</time></div>
          <div class="player-buttons">
            <button type="button" id="voice-download" aria-label="下载">${ICON.download}</button>
            <button type="button" id="voice-toggle" class="play" aria-label="${playing ? "停止" : "播放"}">${playing ? ICON.pause : ICON.play}</button>
            <button type="button" id="voice-delete" class="danger" aria-label="删除">${ICON.trash}</button>
          </div>
        </div>
        <div class="transcript">
          <small>由服务器本地 Whisper 模型识别 · 请核对录音</small>
          ${text ? `<p>${esc(text)}</p>`
            : row.transcript_status === "failed" ? `<button type="button" class="link" id="voice-retry">重试转写</button>`
              : `<p class="muted">${esc(emptyStatus(row) || "转写还没生成")}</p>`}
        </div>
      </div>`;
    $("detail-back").onclick = closeDetail;
    const seek = $("voice-seek");
    const paint = () => {
      const total = voiceAudio.duration && Number.isFinite(voiceAudio.duration) ? voiceAudio.duration : row.duration;
      if (S.playingId !== row.id) return;
      $("voice-now").textContent = mmss(voiceAudio.currentTime);
      $("voice-left").textContent = "-" + mmss(total - voiceAudio.currentTime);
      if (document.activeElement !== seek && total > 0) seek.value = String(Math.round(voiceAudio.currentTime / total * 1000));
    };
    voiceAudio.ontimeupdate = paint;
    voiceAudio.onended = () => { S.playingId = ""; renderVoiceDetail(); };
    seek.oninput = () => {
      if (S.playingId === row.id && voiceAudio.duration) voiceAudio.currentTime = Number(seek.value) / 1000 * voiceAudio.duration;
    };
    paint();
    $("voice-toggle").onclick = async () => {
      if (S.callPhase !== "idle") { toast("通话中不能播放录音"); return; }
      if (S.playingId === row.id && !voiceAudio.paused) {
        stopVoice();
        renderVoiceDetail();
        return;
      }
      try {
        voiceAudio.src = await voiceBlob(row);
        S.playingId = row.id;
        await voiceAudio.play();
        renderVoiceDetail();
      } catch (error) {
        S.playingId = "";
        toast(error.message || "无法播放");
      }
    };
    $("voice-download").onclick = async () => {
      try {
        const link = document.createElement("a");
        link.href = await voiceBlob(row);
        link.download = `simvoice-${day(row.created_at)}-${clockOf(row.created_at).replace(":", "")}.wav`;
        link.click();
      } catch (error) {
        toast(error.message || "下载失败");
      }
    };
    $("voice-delete").onclick = async () => {
      if (!await confirmBox("删除这条录音？", "删除后无法恢复。已分享至其他位置的副本不会删除。", "删除录音", true)) return;
      try {
        await post(`/v1/recordings/${row.id}/delete`);
        S.recordings = S.recordings.filter((item) => item.id !== row.id);
        closeDetail();
      } catch (error) {
        alertBox({ title: "删除失败", message: error.message });
      }
    };
    const retry = $("voice-retry");
    if (retry) {
      retry.onclick = async () => {
        try {
          await post(`/v1/recordings/${row.id}/retry`);
          row.transcript_status = "queued";
          renderVoiceDetail();
          renderVoiceList();
        } catch (error) {
          alertBox({ title: "重试失败", message: error.message });
        }
      };
    }
  }

  // ------------------------------------------------------------ 设置

  function field(title, value) {
    return `<div class="cell"><span>${esc(title)}</span><span class="value">${value}</span></div>`;
  }
  const select = (id, title, options, value) => `<label class="cell"><span>${esc(title)}</span><select id="${id}">${options.map(([v, t]) =>
    `<option value="${esc(v)}" ${String(v) === String(value) ? "selected" : ""}>${esc(t)}</option>`).join("")}</select></label>`;
  const toggle = (id, title, checked) => `<label class="cell"><span>${esc(title)}</span><span class="switch"><input id="${id}" type="checkbox" ${checked ? "checked" : ""}><span></span></span></label>`;
  const networkLabel = (net) => ({ cellular: "4G", wifi: "WiFi", ethernet: "网线", usb: "USB" }[net] || "未上报");
  const simTypeLabel = (type) => ({ physical: "硬件 SIM", esim: "eSIM" }[type] || "未上报");
  const bridgeLabel = (os) => ({ windows: "Windows", macos: "macOS", linux: "Linux", synology: "群晖", fnos: "飞牛" }[os] || "未连接");

  function simStatus(device) {
    const up = (text, cls) => `<span class="${cls}" style="font-size:13px;font-weight:500">${esc(text)}</span>`;
    if (S.linkDown || !device || !device.online) return up("离线", "reds");
    if (device.route_failed) {
      const name = String(device.route_failed).toUpperCase();
      return isConnected(device) ? up(`在线 · ${name}连不上，已切回`, "green") : up(`${name}连不上，已切回，正在连接`, "orange");
    }
    return isConnected(device) ? up("在线", "green") : up("离线", "reds");
  }

  function updateStatus(device) {
    if (device.update_pending) return "等待设备响应…";
    const state = device.update_available ? String(device.ota_state || "") : "";
    if (state === "checking") return "正在检查更新…";
    if (state === "busy") return "设备正在通话或发短信，稍后再更新。";
    if (state === "downloaded") return "已下载，等设备空闲后重启安装。";
    if (state === "installing") return "正在重启安装…";
    if (state.startsWith("failed")) return "上次更新失败。";
    if (!device.update_supported) return "这台设备的脚本太旧，需要联系管理员。";
    if (!device.update_available) return device.latest_version ? "已是最新版本" : "暂无可用更新";
    if (!device.online) return "设备不在线，暂时不能更新。";
    return "";
  }

  const deviceForm = { id: 0, loaded: false, answer_mode: "off", answer_delay: 20, recording: "off", transcribe_language: "auto" };
  let deviceSettingsLoadGen = 0;
  let quietLoadGen = 0;
  // 上网方式（/network，和 App「上网方式」页同一套接口）。
  const netForm = { id: 0, loaded: false, info: null, error: "" };
  async function loadNetwork(device, sheet, force) {
    if (!device || (!force && netForm.id === device.id && netForm.loaded)) return;
    netForm.id = device.id; netForm.loaded = false; netForm.error = "";
    try { netForm.info = await api(`/v1/devices/${device.id}/network`); netForm.loaded = true; }
    catch (error) { netForm.info = null; netForm.error = error.message || "读不到"; }
    if (netForm.id === device.id && sheet && sheets.includes(sheet)) sheet.render();
  }
  const NET_MODES = [["auto", "自动（Wi‑Fi → 桥接 → 4G）"], ["wifi", "Wi‑Fi 优先"], ["usb", "电脑桥接优先"], ["cellular", "4G 优先"]];
  const CELL_MODES = [["allow", "允许"], ["off", "关闭（只用 Wi‑Fi / 桥接）"]];
  const netCommandText = (cmd) => !cmd ? "" : cmd.phase === "done" ? "上次切换已完成"
    : cmd.phase === "failed" ? `上次切换失败${cmd.reason ? "：" + cmd.reason : ""}` : "正在切换，等板子确认…";
  function routeTestText(test) {
    if (!test) return "还没测过";
    const when = test.at ? fullStamp(new Date(test.at * 1000)) : "";
    return `${String(test.route || "").toUpperCase()} · 丢包 ${test.loss}% · 平均 ${test.avg ?? "-"} ms · 最慢 ${test.max ?? "-"} ms${when ? " · " + when : ""}`;
  }
  function logLine(item) {
    const at = item.at ? new Date(item.at * 1000).toLocaleTimeString() : "";
    return `${at} ${item.lv || ""} ${item.t || ""} ${item.line || ""}`;
  }
  // 日志查看：整屏只读文本框 + 关闭按钮。
  function showText(text) {
    const box = document.createElement("textarea");
    box.readOnly = true; box.value = text;
    box.style.cssText = "position:fixed;inset:5vh 4vw;width:92vw;height:82vh;z-index:9999;font:12px ui-monospace,monospace;padding:10px;border-radius:12px;border:1px solid #ccc;background:var(--bg,#fff);color:inherit";
    const close = document.createElement("button");
    close.textContent = "关闭"; close.type = "button";
    close.style.cssText = "position:fixed;right:6vw;bottom:7vh;z-index:10000;padding:8px 18px;border-radius:10px;border:0;background:#1f6feb;color:#fff";
    close.onclick = () => { box.parentNode.removeChild(box); close.parentNode.removeChild(close); };
    document.body.append(box, close);
  }
  // 定时静音 / 关机（和 App 共用同一套 /quiet 接口）。时段是「开始/结束 + 星期」，不是列表。
  const quietForm = { id: 0, loaded: false, mode: "off", start: "23:00", end: "07:00",
    days: [0, 1, 2, 3, 4, 5, 6], tz: "Asia/Shanghai", tzFollow: true, answer: false,
    status: null, error: "" };

  async function loadQuiet(device, sheet, force) {
    if (!device || (!force && quietForm.id === device.id && quietForm.loaded)) return;
    const generation = ++quietLoadGen;
    quietForm.id = device.id;
    quietForm.loaded = false;
    quietForm.error = "";
    try {
      const payload = await api(`/v1/devices/${device.id}/quiet`);
      if (generation !== quietLoadGen) return;   // 期间切了别的卡：回包作废
      const cfg = payload.config || {};
      quietForm.mode = cfg.quiet_mode || "off";
      quietForm.start = cfg.quiet_start || "23:00";
      quietForm.end = cfg.quiet_end || "07:00";
      quietForm.days = Array.isArray(cfg.quiet_days) && cfg.quiet_days.length ? cfg.quiet_days : [0, 1, 2, 3, 4, 5, 6];
      quietForm.tz = cfg.quiet_tz || "Asia/Shanghai";
      quietForm.tzFollow = cfg.quiet_tz_follow !== false;
      quietForm.answer = cfg.quiet_answer === true;
      quietForm.status = payload;
      // 读设置失败时不能显示成「没有设置」：明确提示，保存按钮也禁用。
      if (payload.config_error) quietForm.error = "设置暂时读不到，请稍后再试。";
      quietForm.loaded = true;
    } catch (error) {
      quietForm.error = error.message || "设置读不到";
      quietForm.status = null;
    }
    if (sheet && sheets.includes(sheet)) sheet.render();
  }

  async function loadDeviceSettings(device, sheet) {
    if (!device || (deviceForm.id === device.id && deviceForm.loaded)) return;
    const generation = ++deviceSettingsLoadGen;
    deviceForm.id = device.id;
    deviceForm.loaded = false;
    try {
      const payload = await api(`/v1/devices/${device.id}/settings`);
      if (generation !== deviceSettingsLoadGen) return;   // 期间切了别的卡：回包作废
      const pick = (key) => (payload.overrides && payload.overrides[key] != null ? payload.overrides[key] : payload.effective[key]);
      deviceForm.answer_mode = pick("answer_mode") || "off";
      deviceForm.answer_delay = Math.min(Math.max(Number(pick("answer_delay")) || 20, 5), 20);
      deviceForm.recording = pick("recording") || "off";
      deviceForm.transcribe_language = pick("transcribe_language") || "auto";
      deviceForm.loaded = true;
      if (sheet && sheets.includes(sheet)) sheet.render();
    } catch (_) {
      // 设置读不到时保留默认显示。
    }
  }

  function openSettings() {
    const sheet = openSheet({
      title: "设置",
      render(body, current) {
        current.autoRefresh = true;
        renderSettings(body, current);
      },
    });
    api("/v1/auth/me").then((me) => { S.deletionPurgeAt = me.deletion_purge_at || null; sheet.render(); }).catch(() => {});
    api("/v1/settings").then((prefs) => { S.prefs = prefs; sheet.render(); }).catch(() => {});
  }

  function renderSettings(body, sheet) {
    const device = currentDevice();
    const online = sipOnlineCount();
    const total = Object.keys(S.uas).length;
    const prefs = S.prefs || {};
    const retention = [0, 30, 180].includes(prefs.retention_days) ? prefs.retention_days : 30;
    const notifySupported = "Notification" in window;
    const notifyGranted = notifySupported && Notification.permission === "granted";
    const country = device ? COUNTRIES[String(device.mcc || "")] : null;
    const wifiCapable = device && Array.isArray(device.net_caps) && device.net_caps.includes("wifi");
    const canUpdate = device && device.update_supported && device.update_available && device.online
      && !device.update_pending && S.callPhase === "idle" && !["checking", "downloaded", "installing"].includes(device.ota_state || "");
    const status = device ? updateStatus(device) : "";
    const canReboot = device && device.reboot_supported && device.online && !device.reboot_pending
      && S.callPhase === "idle";
    const rebootStatus = !device ? "" : device.reboot_pending ? "已请求重启，等设备空闲后执行"
      : !device.reboot_supported ? "这台设备的脚本太旧，先更新脚本再重启。" : !device.online ? "设备不在线，暂时不能重启。" : "";
    const purge = S.deletionPurgeAt ? new Date(S.deletionPurgeAt * 1000) : null;

    body.innerHTML = `
      <div class="section"><div class="group">
        <div class="account-line">
          <span class="avatar big" style="color:var(--secondary);font-size:40px">${ICON.person}</span>
          <div style="min-width:0"><strong>${esc(S.email || "未登录")}</strong><small>${esc(location.host)}</small></div>
        </div>
        <div class="pair"><button type="button" id="st-password">修改密码</button><button type="button" id="st-logout" class="danger">退出登录</button></div>
      </div></div>

      <div class="section-head" style="margin:0 16px">本机与服务器</div>
      <div class="section"><div class="group">
        ${field("服务器地址", esc(location.origin))}
        ${field("本机分机号", esc((S.web && S.web.username) || "未设置"))}
        <button class="cell" type="button" id="st-reconnect"><span>网页⇄服务器</span><span class="${online === 0 ? "reds" : online === total ? "green" : "orange"}">${online === 0 ? "通话未连接" : online === total ? "已连接" : `已连接 ${online}/${total}`}</span></button>
        ${sipServers().map((server) => {
          const entry = S.uas[server.host];
          const ok = Boolean(entry && entry.registered);
          return field(server.host, `<span class="${ok ? "green" : "reds"}">${ok ? "已连接" : "未连接"}</span>`);
        }).join("")}
      </div><div class="section-foot">本机分机号是服务器把来电转到这个网页时用的号码，由服务器按账户分配。它不是手机号，也不是 SIM。</div></div>

      <div class="section-head" style="margin:0 16px">SIM</div>
      <div class="section"><div class="group">
        ${S.devices.length ? `<div class="chips">${S.devices.map((item) => `<button type="button" class="chip ${(item.id === S.activeDevice || (S.activeDevice === null && device && item.id === device.id)) ? "on" : ""}" data-device="${item.id}">
          <b><span class="dotmark ${isConnected(item) ? "on" : ""}"></span>${esc(item.name)}</b><small>${esc(item.own || "未识别")}</small></button>`).join("")}</div>` : `<div class="note-cell">尚未读到设备列表</div>`}
        <button class="cell btn" type="button" id="st-add-sim">添加 SIM</button>
        <div class="cell"><span class="link-nodes">设备状态
            <span class="link-node ${device && isConnected(device) ? "ok" : "bad"}">${ICON.antenna}${esc(device ? device.name : "无 SIM")}</span>
            ${device && isConnected(device) ? ICON.arrows : ICON.fail}
            <span class="link-node ${S.linkDown ? "bad" : "ok"}">${ICON.server}服务器</span>
          </span>${simStatus(device)}</div>
        ${device && (device.routes || []).length > 1 ? select("st-route", "语音线路", device.routes.map((r) => [r, r.toUpperCase()]), device.route || "us1") : ""}
        ${device && device.relay_available ? `${toggle("st-relay", "经中转" + (device.relay_name ? `（${device.relay_name}）` : ""), device.relay === true)}
          <div class="note-cell" style="padding-top:0">${esc(device.relay_down ? "中转机暂时停了，已直连所选节点，恢复后自动切回"
            : device.relay_fallback && !device.relay ? "直连连不上，已自动经中转；一小时后再试直连" : "通话先到中转机再转给所选节点，国内网络更稳")}</div>` : ""}
        ${device && device.sip_endpoint ? `<button class="cell btn" type="button" id="st-route-test" ${device.online ? "" : "disabled"}>测这条线路（10 秒）</button>
          <div class="note-cell" style="padding-top:0">${esc(routeTestText(device.route_test))}</div>` : ""}
        ${field("SIM 绑定", device ? "已绑定到本账户" : "未绑定")}
        ${field("SIM 卡归属地", country ? esc(`${country[0]}  +${country[1]}`) : '<span class="orange">未识别</span>')}
        ${field("IMEI", esc((device && device.imei) || "未上报"))}
        ${field("手机号", esc(prettyPhone((device && device.own) || "未上报")))}
        ${device ? `
          ${field("设备型号", esc(device.model_name || "未上报"))}
          ${field("SIM 类型", esc(simTypeLabel(device.sim_type)))}
          ${field("当前网络", esc(networkLabel(device.net)))}
          ${field("PC 桥接", esc(bridgeLabel(device.bridge_os)))}
          ${wifiCapable ? `
            <label class="cell"><input id="st-wifi-ssid" placeholder="WiFi 名称" autocapitalize="none" autocomplete="off"></label>
            <label class="cell"><input id="st-wifi-password" type="password" autocomplete="new-password" placeholder="${device.wifi_secured ? "已设置，留空不修改" : "开放网络可留空"}"></label>
            <button class="cell btn" type="button" id="st-wifi-save">保存 WiFi</button>
            ${device.wifi_pending ? '<div class="note-cell">已保存，等设备应用</div>' : ""}
          ` : field("WiFi 名称", "这台设备没有 WiFi。")}
          ${field("固件版本", esc(device.version || "未上报"))}
          <div class="note-cell">上网方式</div>
          ${netForm.loaded && netForm.info && netForm.info.supported ? `
            ${select("st-net-mode", "主用线路", NET_MODES.filter(([v]) => v !== "wifi" || netForm.info.has_wifi), (netForm.info.state || {}).mode || "auto")}
            ${select("st-net-cell", "这张卡的 4G 上网", CELL_MODES, ((netForm.info.state || {}).cell === "forbid" ? "off" : (netForm.info.state || {}).cell) || "allow")}
            <button class="cell btn" type="button" id="st-net-save">保存上网方式</button>
            ${netForm.info.command ? `<div class="note-cell" style="padding-top:0">${esc(netCommandText(netForm.info.command))}</div>` : ""}`
            : `<div class="note-cell">${esc(netForm.error || (netForm.loaded ? "这台设备的脚本还不支持切换上网方式，请先更新" : "正在读取…"))}</div>`}
          <div class="note-cell">诊断日志</div>
          ${select("st-log-minutes", "上传诊断日志", [[-1, "不改"], [0, "关闭"], [30, "30 分钟"], [120, "2 小时"], [1440, "24 小时"]], -1)}
          <div class="pair"><button type="button" id="st-log-now">立即上传一次</button><button type="button" id="st-log-view">查看日志</button></div>
          <div><button class="cell btn" type="button" id="st-update" ${canUpdate ? "" : "disabled"}>${device.update_available && device.latest_version ? `更新脚本 ${esc(device.latest_version)}` : "更新脚本"}</button>${status ? `<div class="note-cell" style="padding-top:0">${esc(status)}</div>` : ""}</div>
          <div><button class="cell btn" type="button" id="st-reboot" ${canReboot ? "" : "disabled"}>一键重启</button>${rebootStatus ? `<div class="note-cell" style="padding-top:0">${esc(rebootStatus)}</div>` : ""}</div>
          <div class="note-cell">接听设置</div>
          ${select("st-answer", "自动接听", [["off", "关闭"], ["immediate", "服务器立即接听"], ["after_delay", "无人接听后接管"]], deviceForm.answer_mode)}
          <div class="cell"><span>响铃 ${deviceForm.answer_delay} 秒</span><span class="stepper"><button type="button" id="st-delay-minus" aria-label="减少">−</button><button type="button" id="st-delay-plus" aria-label="增加">+</button></span></div>
          ${select("st-recording", "录音范围", [["off", "关闭"], ["automatic", "自动接听的电话"], ["all", "全部 SIM 通话"]], deviceForm.recording)}
          ${select("st-language", "识别语言", [["auto", "自动识别"], ["zh", "中文"], ["en", "English"]], deviceForm.transcribe_language)}
          <button class="cell btn" type="button" id="st-device-save">保存这台 SIM 的设置</button>
          <div class="note-cell">定时静音 / 关机</div>
          ${select("st-quiet-mode", "模式", [["off", "关闭"], ["mute", "静音"], ["poweroff", "关机"]], quietForm.mode)}
          <label class="cell"><span>开始</span><input id="st-quiet-start" type="time" value="${esc(quietForm.start)}" style="width:auto"></label>
          <label class="cell"><span>结束</span><input id="st-quiet-end" type="time" value="${esc(quietForm.end)}" style="width:auto"></label>
          <div class="cell"><span>星期</span><span style="display:flex;gap:6px;flex-wrap:wrap">${["日", "一", "二", "三", "四", "五", "六"].map((label, day) =>
            `<label style="display:inline-flex;align-items:center;gap:2px"><input class="st-quiet-day" type="checkbox" value="${day}" ${quietForm.days.includes(day) ? "checked" : ""}>${label}</label>`).join("")}</span></div>
          <label class="cell"><span>时区</span><input id="st-quiet-tz" list="st-quiet-tz-list" value="${esc(quietForm.tz)}" autocapitalize="none"></label>
          <datalist id="st-quiet-tz-list">${(typeof Intl.supportedValuesOf === "function" ? Intl.supportedValuesOf("timeZone")
            : ["Asia/Shanghai", "Asia/Tokyo", "America/Toronto", "America/Vancouver", "Europe/London", "UTC"])
            .map((zone) => `<option value="${esc(zone)}"></option>`).join("")}</datalist>
          ${toggle("st-quiet-follow", "跟随手机时区", quietForm.tzFollow)}
          ${toggle("st-quiet-answer", "静音时自动接听留言", quietForm.answer)}
          ${(() => {
            const state = quietForm.status;
            let note = quietForm.error || "";
            if (!note && state) {
              if (state.active) note = (state.active === "poweroff" ? "现在按计划关机中" : "现在在静音时段")
                + (state.until ? `，${fullStamp(new Date(state.until * 1000))} 结束` : "");
              else if (state.next) note = `下一段：${fullStamp(new Date(state.next.start * 1000))} 开始`;
              if (state.poweroff_block) note += (note ? "；" : "") + state.poweroff_block;
              if (state.fly) note += "；板子已按计划关着手机网络";
            }
            return note ? `<div class="note-cell" id="st-quiet-note">${esc(note)}</div>` : `<div class="note-cell" id="st-quiet-note" hidden></div>`;
          })()}
          <button class="cell btn" type="button" id="st-quiet-save" ${quietForm.error || !quietForm.loaded ? "disabled" : ""}>保存静音 / 关机设置</button>
          ${S.devices.length > 1 ? '<button class="cell btn" type="button" id="st-rename">重命名这台 SIM</button>' : ""}
          <div class="note-cell">设备管理</div>
          <button class="cell btn" type="button" id="st-transfer">转让给另一个账户</button>
          <button class="cell btn red" type="button" id="st-remove">从账户里移除这台 SIM</button>
        ` : ""}
      </div><div class="section-foot">每台 SIM 的接听设置只对这台生效；短信 / 通话 / 语音列表可在各页顶部按 SIM 筛选（也可选「全部 SIM」）。发出的短信走上面选中的这张。</div></div>

      <div class="section-head" style="margin:0 16px">网页设置</div>
      <div class="section"><div class="group">
        <button class="cell" type="button" id="st-notify"><span>通知权限</span><span class="${notifyGranted ? "green" : "orange"}">${!notifySupported ? "浏览器不支持" : notifyGranted ? "已允许" : Notification.permission === "denied" ? "已被浏览器禁止" : "未允许"}</span></button>
        ${toggle("st-notify-app", "新短信与转写完成时通知 App", prefs.notify_app !== false)}
        ${select("st-retention", "服务器录音保留时长", [[30, "30 天（1 个月）"], [180, "180 天（6 个月）"], [0, "永久"]], retention)}
        <button class="cell btn" type="button" id="st-prefs-save">保存偏好</button>
      </div></div>

      <div class="section-head" style="margin:0 16px">第三方通知</div>
      <div class="section"><div class="group">
        <button class="cell" type="button" id="st-telegram"><span>Telegram 设置</span>${ICON.chevRight}</button>
        ${CHANNELS.map((channel) => `<button class="cell" type="button" data-channel="${channel.id}"><span>${esc(channel.title)}</span>${ICON.chevRight}</button>`).join("")}
      </div></div>

      <div class="section-head" style="margin:0 16px">关于</div>
      <div class="section"><div class="group">
        ${field("网页版本", esc(WEB_VERSION))}
        <a class="cell btn" href="/v1/privacy" target="_blank" rel="noopener" style="text-decoration:none">隐私政策</a>
      </div></div>

      <div class="section"><div class="group">
        ${purge ? `<div class="cell reds">账户将于以下时间删除： ${esc(fullStamp(purge))}</div><button class="cell btn" type="button" id="st-cancel-delete">撤销注销</button>`
          : '<button class="cell btn red" type="button" id="st-delete">注销账户</button>'}
      </div><div class="section-foot">申请后有 7 天等待期，可随时撤销；期满后账户和数据会被永久删除。</div></div>`;

    const $$ = (selector) => body.querySelector(selector);
    const bind = (selector, handler) => { const node = $$(selector); if (node) node.onclick = handler; };

    bind("#st-password", openChangePassword);
    bind("#st-logout", async () => {
      try { await post("/v1/auth/logout"); } catch (_) {}
      logout();
    });
    bind("#st-reconnect", async () => {
      await refreshSlow();
      stopSIP();
      connectSIP();
      toast("正在重新连接语音节点");
      sheet.render();
    });
    const chips = $$(".chips");
    if (chips) {
      chips.onclick = (event) => {
        const chip = event.target.closest("[data-device]");
        if (!chip) return;
        setActiveDevice(Number(chip.dataset.device));
        deviceForm.loaded = false;
        sheet.render();
      };
    }
    bind("#st-add-sim", openAddSim);
    const route = $$("#st-route");
    if (route) {
      route.onchange = async () => {
        try {
          await post(`/v1/devices/${device.id}/route`, { route: route.value });
          await reloadDevices();
          sheet.render();
        } catch (error) {
          alertBox({ title: "切换失败", message: error.message });
          sheet.render();
        }
      };
    }
    const ssid = $$("#st-wifi-ssid");
    if (ssid) {
      ssid.value = device.wifi_ssid || "";
      bind("#st-wifi-save", async () => {
        const password = $$("#st-wifi-password").value;
        const nameSize = new TextEncoder().encode(ssid.value).length;
        const secretSize = new TextEncoder().encode(password).length;
        if (nameSize > 32 || (secretSize !== 0 && (secretSize < 8 || secretSize > 63))) {
          alertBox({ title: "无法保存", message: "WiFi 名称最长 32 字节，密码要 8 到 63 位" });
          return;
        }
        try {
          const payload = { ssid: ssid.value };
          if (password) payload.password = password;
          await post(`/v1/devices/${device.id}/wifi`, payload);
          await reloadDevices();
          sheet.render();
        } catch (error) {
          alertBox({ title: "保存失败", message: error.message });
        }
      });
    }
    bind("#st-update", async () => {
      if (!await confirmBox("更新设备脚本？", `将把 ${device.name} 从 ${device.version || "-"} 更新到 ${device.latest_version || "-"}。更新时设备会重启，期间这张卡不能收发。`)) return;
      if (!await confirmBox("再次确认", "一键更新可能会失败。失败后设备可能无法联网，只能联系管理员恢复。", "仍要更新", true)) return;
      try {
        await post(`/v1/devices/${device.id}/update`);
        await reloadDevices();
        sheet.render();
      } catch (error) {
        alertBox({ title: "更新失败", message: error.message });
      }
    });
    bind("#st-reboot", async () => {
      if (!await confirmBox("确认重启这台 SIM？", "重启期间这张卡暂时不能打电话和收发短信。", "重启", true)) return;
      try {
        await post(`/v1/devices/${device.id}/reboot`);
        await reloadDevices();
        sheet.render();
        toast("已发送重启请求，设备空闲后会重启");
      } catch (error) {
        alertBox({ title: "重启失败", message: error.message });
      }
    });
    const keep = (id, key) => {
      const node = $$(id);
      if (node) node.onchange = () => { deviceForm[key] = node.value; };
    };
    keep("#st-answer", "answer_mode");
    keep("#st-recording", "recording");
    keep("#st-language", "transcribe_language");
    const qkeep = (id, key) => {
      const node = $(id);
      if (node) node.onchange = () => {
        quietForm[key] = node.value;
        if (key === "mode") sheet.render();
      };
    };
    qkeep("#st-quiet-mode", "mode");
    qkeep("#st-quiet-start", "start");
    qkeep("#st-quiet-end", "end");
    qkeep("#st-quiet-tz", "tz");
    const qtoggle = (id, key) => {
      const node = $(id);
      if (node) node.onchange = () => { quietForm[key] = node.checked; };
    };
    qtoggle("#st-quiet-follow", "tzFollow");
    qtoggle("#st-quiet-answer", "answer");
    for (const node of body.querySelectorAll(".st-quiet-day")) {
      node.onchange = () => {
        quietForm.days = Array.from(body.querySelectorAll(".st-quiet-day:checked")).map((item) => Number(item.value));
      };
    }
    bind("#st-quiet-save", async () => {
      const days = Array.from(body.querySelectorAll(".st-quiet-day:checked")).map((item) => Number(item.value));
      if (!days.length) { alertBox({ title: "保存失败", message: "请至少选择一天" }); return; }
      if (quietForm.mode === "poweroff" && quietForm.status && quietForm.status.poweroff_allowed === false) {
        alertBox({ title: "不能设定时关机", message: quietForm.status.poweroff_block || "这张卡现在不支持关机" });
        return;
      }
      try {
        await post(`/v1/devices/${device.id}/quiet`, {
          quiet_mode: quietForm.mode,
          quiet_start: quietForm.start,
          quiet_end: quietForm.end,
          quiet_days: days,
          quiet_tz: quietForm.tz,
          quiet_tz_follow: quietForm.tzFollow,
          quiet_answer: quietForm.answer,
        });
        await loadQuiet(device, sheet, true);
        alertBox({ title: "已保存", message: "服务器已确认：这台 SIM 的静音 / 关机设置已生效" });
      } catch (error) {
        alertBox({ title: "保存失败", message: error.message });
      }
    });
    bind("#st-delay-minus", () => { deviceForm.answer_delay = Math.max(5, deviceForm.answer_delay - 5); sheet.render(); });
    bind("#st-delay-plus", () => { deviceForm.answer_delay = Math.min(20, deviceForm.answer_delay + 5); sheet.render(); });
    bind("#st-device-save", async () => {
      try {
        await post(`/v1/devices/${device.id}/settings`, {
          answer_mode: deviceForm.answer_mode,
          answer_delay: deviceForm.answer_delay,
          recording: deviceForm.recording,
          transcribe_language: deviceForm.transcribe_language,
          transcribe_language_used: deviceForm.transcribe_language === "auto" ? "" : deviceForm.transcribe_language,
        });
        alertBox({ title: "已保存", message: "服务器已确认：这台 SIM 的设置已生效" });
      } catch (error) {
        alertBox({ title: "保存失败", message: error.message });
      }
    });
    const relay = $$("#st-relay");
    if (relay) {
      relay.onchange = async () => {
        try {
          await post(`/v1/devices/${device.id}/route`, { route: device.route || "us1", relay: relay.checked });
          await reloadDevices();
        } catch (error) {
          alertBox({ title: "切换失败", message: error.message });
        }
        sheet.render();
      };
    }
    bind("#st-route-test", async () => {
      try {
        await post(`/v1/devices/${device.id}/route-test`);
        toast("已让板子测速，约 20 秒后出结果");
        setTimeout(async () => { try { await reloadDevices(); if (sheets.includes(sheet)) sheet.render(); } catch (_) {} }, 20000);
      } catch (error) {
        alertBox({ title: "测速失败", message: error.message });
      }
    });
    bind("#st-net-save", async () => {
      const mode = $$("#st-net-mode").value;
      const cell = $$("#st-net-cell").value;
      if (cell === "off" && !await confirmBox("关闭这张卡的 4G 上网？", "关闭后板子只用 Wi‑Fi 或电脑桥接上网；它们都断了板子会离线。", "关闭", true)) return;
      try {
        await post(`/v1/devices/${device.id}/network`, { mode, cell });
        toast("已发给板子，等它确认");
        await loadNetwork(device, sheet, true);
        setTimeout(() => loadNetwork(device, sheet, true), 8000);
      } catch (error) {
        alertBox({ title: "保存失败", message: error.message });
      }
    });
    const logMinutes = $$("#st-log-minutes");
    if (logMinutes) {
      logMinutes.onchange = async () => {
        const minutes = Number(logMinutes.value);
        if (minutes < 0) return;
        try {
          await post(`/v1/devices/${device.id}/logs`, { minutes });
          toast(minutes ? "已打开诊断日志上传" : "已关闭诊断日志上传");
        } catch (error) {
          alertBox({ title: "设置失败", message: error.message });
        }
      };
    }
    bind("#st-log-now", async () => {
      try { await post(`/v1/devices/${device.id}/logs/now`); toast("已请求，板子在线时马上上传"); }
      catch (error) { alertBox({ title: "请求失败", message: error.message }); }
    });
    bind("#st-log-view", async () => {
      try {
        const page = await api(`/v1/devices/${device.id}/logs`);
        const lines = (page.items || []).slice(0, 300).map(logLine);
        showText(lines.length ? lines.join("\n") : "还没有日志。先打开「上传诊断日志」或点「立即上传一次」。");
      } catch (error) {
        alertBox({ title: "读取失败", message: error.message });
      }
    });
    bind("#st-transfer", async () => {
      const email = await alertBox({
        title: "转让这台 SIM",
        message: "对方要先注册账户；对方确认后才转过去。",
        input: { value: "", placeholder: "对方的邮箱" },
        buttons: [{ label: "取消", value: false }, { label: "转让", value: true, strong: true }],
      });
      if (!email || !String(email).trim()) return;
      try {
        await post(`/v1/devices/${device.id}/transfer`, { email: String(email).trim() });
        alertBox({ title: "已发出", message: "等对方确认后，这台 SIM 就归对方了。" });
      } catch (error) {
        alertBox({ title: "转让失败", message: error.message });
      }
    });
    bind("#st-remove", async () => {
      const mode = await alertBox({
        title: "从账户里移除这台 SIM？",
        message: "只移除绑定：短信和通话记录保留，板子可以重新添加。\n移除并删除信息：这台 SIM 的短信、通话记录、录音一起删除（先进回收站）。",
        buttons: [{ label: "取消", value: false }, { label: "只移除绑定", value: "unbind" }, { label: "移除并删除信息", value: "wipe", strong: true }],
      });
      if (!mode) return;
      if (!await confirmBox("再次确认", mode === "wipe" ? "移除后这台 SIM 的数据会一起删除。" : "移除后这台 SIM 不再收发短信和电话，直到重新添加。", "移除", true)) return;
      try {
        await post(`/v1/devices/${device.id}/remove`, { mode });
        await reloadDevices();
        sheet.render();
        toast("已移除");
      } catch (error) {
        alertBox({ title: "移除失败", message: error.message });
      }
    });
    bind("#st-rename", async () => {
      const name = await alertBox({
        title: "重命名这台 SIM",
        input: { value: device.name, placeholder: "名称" },
        buttons: [{ label: "取消", value: false }, { label: "保存", value: true, strong: true }],
      });
      if (!name || !name.trim()) return;
      try {
        await post(`/v1/devices/${device.id}`, { name: name.trim() });
        await reloadDevices();
        sheet.render();
      } catch (error) {
        alertBox({ title: "保存失败", message: error.message });
      }
    });
    bind("#st-notify", async () => {
      await enableNotifications();
      sheet.render();
    });
    bind("#st-prefs-save", async () => {
      if (!S.prefs) return;
      const next = Object.assign({}, S.prefs, {
        notify_app: $$("#st-notify-app").checked,
        retention_days: Number($$("#st-retention").value),
      });
      try {
        S.prefs = await post("/v1/settings", next);
        alertBox({ title: "已保存", message: "服务器已确认：设置已生效" });
      } catch (error) {
        alertBox({ title: "保存失败", message: error.message });
      }
    });
    bind("#st-telegram", openTelegram);
    for (const node of body.querySelectorAll("[data-channel]")) {
      node.onclick = () => openChannel(CHANNELS.find((item) => item.id === node.dataset.channel));
    }
    bind("#st-delete", openDeleteAccount);
    bind("#st-cancel-delete", async () => {
      try {
        await post("/v1/auth/delete/cancel");
        S.deletionPurgeAt = null;
        sheet.render();
      } catch (error) {
        alertBox({ title: "撤销失败", message: error.message });
      }
    });

    loadDeviceSettings(device, sheet);
    loadQuiet(device, sheet);
    loadNetwork(device, sheet);
  }

  async function reloadDevices() {
    const page = await api("/v1/devices");
    S.devices = page.items || S.devices;
    renderAll();
  }

  async function enableNotifications() {
    if (!("Notification" in window)) { toast("这个浏览器不支持网页通知"); return; }
    if (Notification.permission === "denied") {
      alertBox({ title: "通知已被禁止", message: "请在浏览器地址栏的网站设置里允许通知。" });
      return;
    }
    try { await Notification.requestPermission(); } catch (_) {}
    renderMessages();
    if (Notification.permission === "granted") toast("通知已开启");
  }

  function openChangePassword() {
    openSheet({
      title: "修改密码",
      left: "取消",
      right: "保存",
      async onRight(sheet) {
        const oldValue = sheet.body.querySelector("#pw-old").value;
        const newValue = sheet.body.querySelector("#pw-new").value;
        const again = sheet.body.querySelector("#pw-again").value;
        const showError = (text) => { const node = sheet.body.querySelector("#pw-error"); node.textContent = text; node.hidden = false; };
        if (newValue !== again) { showError("两次输入的密码不一致"); return; }
        if (S.callPhase !== "idle") { showError("通话结束后才能修改密码"); return; }
        try {
          await post("/v1/auth/password", { old_password: oldValue, new_password: newValue });
          sheet.close();
          // 服务器会作废旧 SIP 凭据，这里重新领取并注册。
          stopSIP();
          const account = await api("/v1/voice/account");
          S.web = account.web || null;
          connectSIP();
          alertBox({ title: "已修改", message: "密码已修改，其他设备需要重新登录。" });
        } catch (error) {
          showError(error.message);
        }
      },
      render(body) {
        body.innerHTML = `<div class="section"><div class="group">
          <label class="cell"><input id="pw-old" type="password" autocomplete="current-password" placeholder="旧密码"></label>
          <label class="cell"><input id="pw-new" type="password" autocomplete="new-password" placeholder="新密码"></label>
          <label class="cell"><input id="pw-again" type="password" autocomplete="new-password" placeholder="确认新密码"></label>
          <div class="err-cell" id="pw-error" hidden></div>
        </div><div class="section-foot">密码至少 8 位</div></div>`;
      },
    });
  }

  function openAddSim() {
    openSheet({
      title: "添加 SIM",
      right: "添加",
      async onRight(sheet) {
        const value = (id) => sheet.body.querySelector(id).value.trim();
        const showError = (text) => { const node = sheet.body.querySelector("#claim-error"); node.textContent = text; node.hidden = false; };
        if (!/^[0-9]{6}$/.test(value("#claim-code"))) { showError("请输入 6 位数字认领码"); return; }
        try {
          await post("/v1/devices/claim", { imei: value("#claim-imei"), number: value("#claim-number"), code: value("#claim-code") });
          await reloadDevices();
          sheet.close();
        } catch (error) {
          showError(error.message);
        }
      },
      render(body) {
        body.innerHTML = `<div class="section"><div class="group">
          <label class="cell"><input id="claim-imei" inputmode="numeric" placeholder="IMEI"></label>
          <label class="cell"><input id="claim-number" inputmode="tel" placeholder="手机号（含 + 国家码）"></label>
          <label class="cell"><input id="claim-code" inputmode="numeric" placeholder="认领码（6 位数字）"></label>
          <div class="err-cell" id="claim-error" hidden></div>
        </div><div class="section-foot">输入 IMEI、设备上的手机号，以及设备串口日志里的 6 位认领码（[CLAIM_CODE] xxxxxx）</div></div>`;
      },
    });
  }

  function openTelegram() {
    let config = null;
    const sheet = openSheet({
      title: "Telegram 设置",
      left: "返回",
      render(body, current) {
        if (!config) { body.innerHTML = '<div class="plain-empty">读取中…</div>'; return; }
        body.innerHTML = `<div class="section"><div class="group">
            ${toggle("tg-enabled", "启用我的 Telegram 通知", config.enabled)}
            ${toggle("tg-transcript", "转写完成时通知 Telegram", S.prefs ? S.prefs.notify_telegram !== false : true)}
          </div></div>
          <div class="section-head" style="margin:0 16px">Chat ID</div>
          <div class="section"><div class="group">
            <label class="cell"><input id="tg-chat" autocomplete="off" placeholder="数字，群组为负数"></label>
          </div></div>
          <div class="section-head" style="margin:0 16px">Bot Token</div>
          <div class="section"><div class="group">
            ${config.bot_token_set ? field("已保存", `<span style="font:12px ui-monospace,Menlo,monospace">${esc(config.bot_token_masked)}</span>`) : ""}
            <label class="cell"><input id="tg-token" type="password" autocomplete="off" placeholder="${config.bot_token_set ? "粘贴新的 Token 可替换" : "粘贴 Bot Token"}"></label>
          </div><div class="section-foot">服务器按你的账户把短信、来电和转写转发到你的 Telegram。</div></div>
          <div class="section"><div class="group">
            <button class="cell btn" type="button" id="tg-save">保存 Telegram</button>
            <button class="cell btn" type="button" id="tg-test" ${config.enabled ? "" : "disabled"}>发送测试消息</button>
          </div></div>`;
        body.querySelector("#tg-chat").value = config.chat_id || "";
        body.querySelector("#tg-save").onclick = async () => {
          try {
            const payload = { enabled: body.querySelector("#tg-enabled").checked, chat_id: body.querySelector("#tg-chat").value.trim() };
            const token = body.querySelector("#tg-token").value.trim();
            if (token) payload.bot_token = token;
            await post("/v1/telegram", payload);
            if (S.prefs) {
              S.prefs = await post("/v1/settings", Object.assign({}, S.prefs, { notify_telegram: body.querySelector("#tg-transcript").checked }));
            }
            config = await api("/v1/telegram");
            current.render();
            alertBox({ title: "已保存", message: "服务器已确认：Telegram 设置已生效" });
          } catch (error) {
            alertBox({ title: "保存失败", message: error.message });
          }
        };
        body.querySelector("#tg-test").onclick = async () => {
          try {
            await post("/v1/telegram/test");
            alertBox({ title: "已发送", message: "请到 Telegram 里确认收到测试消息" });
          } catch (error) {
            alertBox({ title: "发送失败", message: error.message });
          }
        };
      },
    });
    api("/v1/telegram").then((value) => { config = value; sheet.render(); })
      .catch((error) => { sheet.body.innerHTML = `<div class="plain-empty">${esc(error.message)}</div>`; });
  }

  function openChannel(channel) {
    let state = null;
    let message = "";
    const load = async (sheet) => {
      const page = await api("/v1/notify/channels");
      state = (page.items || []).find((item) => item.channel === channel.id)
        || { enabled: false, configured: false, keywords: "", values: {}, masked: {} };
      if (channel.id === "email" && !(state.values || {}).port) state.values = Object.assign({}, state.values, { port: "465" });
      sheet.render();
    };
    const sheet = openSheet({
      title: channel.title,
      left: "返回",
      render(body, current) {
        if (!state) { body.innerHTML = '<div class="plain-empty">读取中…</div>'; return; }
        body.innerHTML = `<div class="section-head" style="margin:0 16px">转发设置</div>
          <div class="section"><div class="group">
            ${toggle("ch-enabled", "启用转发", state.enabled)}
            ${channel.fields.map(([key, label, secret]) => {
              const hint = secret && (state.masked || {})[key] ? `${label}  ${state.masked[key]}` : label;
              return `<label class="cell"><input data-key="${key}" type="${secret ? "password" : "text"}" autocomplete="off" autocapitalize="none" placeholder="${esc(hint)}"></label>`;
            }).join("")}
          </div><div class="section-foot">${esc(channel.hint)}</div></div>
          <div class="section"><div class="group"><label class="cell"><input id="ch-keywords" placeholder="关键词"></label></div>
            <div class="section-foot">用逗号分隔。留空表示全部转发。</div></div>
          <div class="section"><div class="group">
            <button class="cell btn" type="button" id="ch-save">保存</button>
            <button class="cell btn" type="button" id="ch-test" ${state.configured ? "" : "disabled"}>发送测试消息</button>
            <button class="cell btn red" type="button" id="ch-delete" ${state.configured ? "" : "disabled"}>删除这个渠道</button>
          </div></div>
          ${message ? `<div class="section"><div class="group"><div class="note-cell">${esc(message)}</div></div></div>` : ""}`;
        for (const node of body.querySelectorAll("[data-key]")) node.value = (state.values || {})[node.dataset.key] || "";
        body.querySelector("#ch-keywords").value = state.keywords || "";
        const run = async (action, success) => {
          const payload = action ? {} : {
            enabled: body.querySelector("#ch-enabled").checked,
            keywords: body.querySelector("#ch-keywords").value,
            config: Object.fromEntries([...body.querySelectorAll("[data-key]")].map((node) => [node.dataset.key, node.value])),
          };
          try {
            await post(`/v1/notify/channels/${channel.id}${action ? "/" + action : ""}`, payload);
            message = success;
            if (action === "test") current.render(); else await load(current);
          } catch (error) {
            message = error.message;
            current.render();
          }
        };
        body.querySelector("#ch-save").onclick = () => run(null, "已保存");
        body.querySelector("#ch-test").onclick = () => run("test", "已发送");
        body.querySelector("#ch-delete").onclick = async () => {
          if (await confirmBox("删除这个渠道？", "删除后不再转发到这里。", "删除", true)) run("delete", "已删除");
        };
      },
    });
    load(sheet).catch((error) => { sheet.body.innerHTML = `<div class="plain-empty">${esc(error.message)}</div>`; });
  }

  // 和 App 一样：三次确认，最后一步输入密码。
  function openDeleteAccount() {
    let step = 1;
    openSheet({
      title: "注销账户",
      left: "取消",
      render(body, sheet) {
        const texts = {
          1: ["确定要注销这个账户吗？", "账户、设备绑定、短信、通话记录、录音、转写和通讯录备注都会被删除。"],
          2: ["注销有 7 天等待期", "这 7 天内账户照常可用，通知也会继续发送，你可以在设置最底部撤销。"],
          3: ["输入密码完成确认", "服务器只保留一条不含邮箱、号码或内容的审计记录。"],
        }[step];
        body.innerHTML = `<div class="section-head" style="margin:0 16px">确认 ${step} / 3</div>
          <div class="section"><div class="group"><div class="cell" style="display:block"><strong>${esc(texts[0])}</strong><div style="margin-top:6px;color:var(--secondary);font-size:14px">${esc(texts[1])}</div></div>
          ${step === 3 ? '<label class="cell"><input id="del-password" type="password" autocomplete="current-password" placeholder="密码"></label>' : ""}
          <div class="err-cell" id="del-error" hidden></div></div></div>
          <div class="section"><div class="group"><button class="cell btn red center" type="button" id="del-next">${step === 3 ? "确认注销" : "继续注销"}</button></div></div>`;
        body.querySelector("#del-next").onclick = async () => {
          if (step < 3) { step += 1; sheet.render(); return; }
          try {
            const reply = await post("/v1/auth/delete", { password: body.querySelector("#del-password").value, confirm: true });
            S.deletionPurgeAt = reply.purge_at || null;
            sheet.close();
            const top = sheets[sheets.length - 1];
            if (top) top.render();
          } catch (error) {
            const node = body.querySelector("#del-error");
            node.textContent = error.message;
            node.hidden = false;
          }
        };
      },
    });
  }

  // ------------------------------------------------------------ SIP / 通话

  function iceConfig() {
    // 不要加没验证过的公共 STUN：stun.qq.com 不响应时收集要等约 40 秒，INVITE 也被拖住。
    // 只用服务端下发的 STUN / TURN（TURN 是短期凭据，用前会先刷新）。
    const own = (S.web && S.web.stun) || [];
    const servers = own.length ? [{ urls: own }] : [];
    if (S.web && S.web.turn && S.web.turn.urls) {
      servers.push({ urls: S.web.turn.urls, username: S.web.turn.username, credential: S.web.turn.credential });
    }
    return { iceServers: servers };
  }

  // TURN 凭据 1 小时过期：拨号 / 接听前 5 分钟内过期就重新领一次，别等 ICE 失败。
  async function ensureFreshTurn() {
    const turn = S.web && S.web.turn;
    if (!turn || !turn.expires_at) return;
    if (Number(turn.expires_at) - Date.now() / 1000 > 300) return;
    if (S.turnRefreshing) return;
    S.turnRefreshing = true;
    try {
      const account = await api("/v1/voice/account");
      if (account.web) S.web = account.web;
    } catch (_) {
      // 刷新失败先用旧凭据试；真正失败由通话本身提示。
    } finally {
      S.turnRefreshing = false;
    }
  }

  function sipServers() {
    if (!S.web) return [];
    if (Array.isArray(S.web.servers) && S.web.servers.length) return S.web.servers;
    return [{ host: S.web.host, ws_path: S.web.ws_path || "/ws" }];
  }
  const sipOnlineCount = () => Object.values(S.uas).filter((entry) => entry.registered).length;
  const sipReady = () => sipOnlineCount() > 0 && S.callPhase === "idle";

  function updateSipStatus() {
    const notice = $("dial-notice");
    const total = Object.keys(S.uas).length;
    const online = sipOnlineCount();
    if (notice) {
      notice.textContent = !S.web ? (S.voiceError || "网页通话未开通")
        : online === 0 ? "通话还没连接" : online < total ? `已连接 ${online}/${total} 个语音节点` : "";
    }
    const top = sheets[sheets.length - 1];
    if (top && top.autoRefresh && !top.node.contains(document.activeElement)) top.render();
  }

  function connectSIP() {
    if (!S.web) { updateSipStatus(); return; }
    S.uas = {};
    for (const server of sipServers()) {
      const entry = { host: server.host, registered: false, ua: null };
      S.uas[server.host] = entry;
      const socket = new JsSIP.WebSocketInterface("wss://" + location.host + (server.ws_path || "/ws"));
      const ua = new JsSIP.UA({
        sockets: [socket],
        uri: "sip:" + S.web.username + "@" + server.host,
        password: S.web.password,
        register: true,
        register_expires: 60,
        session_timers: false,
        user_agent: "SimVoice Web",
      });
      entry.ua = ua;
      ua.on("registered", () => {
        entry.registered = true;
        clearTimeout(entry.retry);
        updateSipStatus();
      });
      ua.on("unregistered", () => { entry.registered = false; updateSipStatus(); });
      ua.on("disconnected", () => { entry.registered = false; updateSipStatus(); });
      ua.on("registrationFailed", () => {
        entry.registered = false;
        updateSipStatus();
        // 新账号的 US2 分机由 node_sync 15 秒内同步过去；失败后自动重试，页面不用重开。
        clearTimeout(entry.retry);
        entry.retry = setTimeout(() => {
          try { ua.register(); } catch (_) {}
        }, 15000);
      });
      ua.on("newRTCSession", (event) => {
        if (event.originator !== "remote") return;
        const session = event.session;
        if (S.session) {
          const stale = (typeof S.session.isEnded === "function" && S.session.isEnded()) || S.callPhase === "idle";
          if (!stale) {
            // 真正还有一通在通话中，才拒绝新来电；已结束的旧会话先清掉。
            try { session.terminate(); } catch (_) {}
            return;
          }
          S.session = null;
        }
        beginIncoming(session);
      });
      ua.start();
    }
    updateSipStatus();
  }

  function stopSIP() {
    closeCall();
    for (const entry of Object.values(S.uas)) {
      clearTimeout(entry.retry);
      try { entry.ua.stop(); } catch (_) {}
    }
    S.uas = {};
  }

  function attachAudio(stream) {
    if (!stream) return;
    if (audio.srcObject !== stream) audio.srcObject = stream;
    audio.muted = false;
    audio.volume = 1;
    audio.play().catch(() => {});
  }

  function unlockAudio() {
    audio.muted = false;
    audio.volume = 1;
    audio.play().catch(() => {});
  }

  const hookedPeerConnections = new WeakSet();

  function hookPeerConnection(pc, session) {
    if (!pc || hookedPeerConnections.has(pc)) return;
    hookedPeerConnections.add(pc);
    // JsSIP 可能在 ua.call()/newRTCSession 返回前就建好 PC 并加好远端 track；
    // 除了监听 track 事件，还要主动从 receiver 上把已有音轨挂到 <audio>。
    const attachReceiverTracks = () => {
      const stream = new MediaStream();
      pc.getReceivers().forEach((receiver) => {
        if (receiver.track) stream.addTrack(receiver.track);
      });
      if (stream.getAudioTracks().length) attachAudio(stream);
    };
    pc.__xdAttachTracks = attachReceiverTracks;
    pc.addEventListener("track", (trackEvent) => {
      if (trackEvent.streams && trackEvent.streams[0]) attachAudio(trackEvent.streams[0]);
      else attachReceiverTracks();
    });
    pc.addEventListener("iceconnectionstatechange", () => {
      if (S.session !== session) return;
      $("call-media").textContent = pc.iceConnectionState;
      if (pc.iceConnectionState === "failed" && S.callPhase !== "idle") {
        $("call-state").textContent = "媒体连接失败";
        clearInterval(S.timer);
      }
    });
    attachReceiverTracks();
  }

  function hookSession(session) {
    if (session._connection) hookPeerConnection(session._connection, session);
    session.on("peerconnection", (event) => hookPeerConnection(event.peerconnection, session));
    // JsSIP 默认等 ICE 全部收集完才发 INVITE / 200 OK。拿到第一个候选后最多再等 2 秒，
    // 这样某个 STUN 或 TURN 没响应时也不会卡住呼叫。ready 重复调用无副作用。
    let iceTimer = null;
    session.on("icecandidate", (event) => {
      if (iceTimer) return;
      iceTimer = setTimeout(() => { iceTimer = null; event.ready(); }, 2000);
    });
    session.on("addstream", (event) => attachAudio(event.stream));
    session.on("progress", () => {
      if (S.callPhase === "outgoing") $("call-state").textContent = "响铃中…";
    });
    session.on("confirmed", () => {
      S.callPhase = "active";
      S.startedAt = Date.now();
      clearTimeout(S.watchdog);
      if (session._connection && session._connection.__xdAttachTracks) session._connection.__xdAttachTracks();
      $("incoming-actions").hidden = true;
      $("active-actions").hidden = false;
      startCallTimer();
    });
    // 只结束当前这条会话：旧会话迟到的事件不能把新来电/新拨号清掉。
    session.on("ended", () => { if (S.session === session) closeCall(); });
    session.on("failed", (event) => {
      if (S.session !== session) return;
      const reason = event && event.cause ? String(event.cause) : "通话失败";
      // 对方挂断，或 App、别的网页先接了：这不是错误，未接提醒由通话记录负责。
      if (S.callPhase === "incoming" && /cancel/i.test(reason)) { closeCall(); return; }
      toast(reason === "Busy" ? "对方忙" : "无法接通（" + reason + "）");
      closeCall();
    });
  }

  function setMuteButton() {
    const button = $("mute-btn");
    button.classList.toggle("on", S.muted);
    button.querySelector("span").innerHTML = S.muted ? ICON.micOff : ICON.mic;
    button.querySelector("small").textContent = S.muted ? "取消静音" : "静音";
  }

  function showCallOverlay(phase, number) {
    stopVoice();
    S.callPhase = phase;
    S.remoteNumber = number || "";
    const name = contactName(number);
    const shown = displayNumber(number, (dialDevice() || {}).id);
    $("call-name").textContent = name || shown || "未知号码";
    $("call-number").textContent = name ? shown : "";
    $("call-number").hidden = !name;
    $("call-keypad-wrap").hidden = true;
    $("call-digits").innerHTML = "&nbsp;";
    $("keypad-btn").querySelector("small").textContent = "键盘";
    setMuteButton();
    $("incoming-actions").hidden = phase !== "incoming";
    $("active-actions").hidden = phase === "incoming";
    $("call-overlay").classList.remove("hidden");
    document.title = (phase === "incoming" ? "来电 · " : "通话 · ") + (number || "");
  }

  function startCallTimer() {
    clearInterval(S.timer);
    const paint = () => {
      const seconds = Math.max(0, Math.floor((Date.now() - S.startedAt) / 1000));
      const body = seconds >= 3600
        ? `${Math.floor(seconds / 3600)}:${pad2(Math.floor(seconds % 3600 / 60))}:${pad2(seconds % 60)}`
        : `${pad2(Math.floor(seconds / 60))}:${pad2(seconds % 60)}`;
      $("call-state").textContent = body;
    };
    paint();
    S.timer = setInterval(paint, 1000);
  }

  function closeCall() {
    clearInterval(S.timer);
    clearInterval(S.mediaTimer);
    clearTimeout(S.watchdog);
    S.timer = null;
    S.mediaTimer = null;
    S.watchdog = null;
    S.callPhase = "idle";
    S.callStartedAt = 0;
    S.remoteNumber = "";
    S.muted = false;
    S.session = null;
    audio.srcObject = null;
    $("call-overlay").classList.add("hidden");
    $("call-keypad-wrap").hidden = true;
    refreshTitle();
  }

  function armCallWatchdog() {
    clearTimeout(S.watchdog);
    // 呼出/来电超过 75 秒还没接通：认为这条会话已经僵死，主动释放，别阻塞下一次拨号。
    S.watchdog = setTimeout(() => {
      if (S.callPhase !== "outgoing" && S.callPhase !== "incoming") return;
      const session = S.session;
      try { if (session) session.terminate(); } catch (_) {}
      closeCall();
      toast("通话超时，已释放");
    }, 75000);
  }

  function beginIncoming(session) {
    S.session = session;
    S.callStartedAt = Date.now();
    hookSession(session);
    showCallOverlay("incoming", session.remote_identity && session.remote_identity.uri ? session.remote_identity.uri.user : "");
    $("call-state").textContent = "来电";
    armCallWatchdog();
    if (!pageIsWatched()) showNotification("来电", nameOf(S.remoteNumber), "call-" + S.callStartedAt);
  }

  async function answerCall() {
    if (!S.session || S.callPhase !== "incoming") return;
    unlockAudio();            // 必须在用户点击的同一个任务里解锁音频，不能等网络刷新
    await ensureFreshTurn();
    if (!S.session || S.callPhase !== "incoming") return;   // 等凭据期间已经挂了
    $("call-state").textContent = "接听中…";
    try {
      S.session.answer({
        mediaConstraints: { audio: true, video: false },
        pcConfig: iceConfig(),
      });
    } catch (error) {
      toast("无法接听：" + (error.message || "麦克风不可用"));
      try { S.session.terminate(); } catch (_) {}
      closeCall();
    }
  }

  async function startCall(rawNumber, useDevice = true) {
    if (!S.web) { toast(S.voiceError || "通话未连接"); return; }
    unlockAudio();            // 先解锁，避免等 TURN 刷新后 Safari 不认这次点击
    await ensureFreshTurn();
    if (S.session) {
      const ended = typeof S.session.isEnded === "function" && S.session.isEnded();
      const stuck = S.callPhase !== "idle" && S.callStartedAt && Date.now() - S.callStartedAt > 70000;
      if (ended || S.callPhase === "idle" || stuck) {
        // 上一通已经结束或卡死：先释放，允许继续拨，而不是永久提示“当前已有通话”。
        try { S.session.terminate(); } catch (_) {}
        closeCall();
      } else {
        toast("当前已有通话");
        return;
      }
    }
    const number = useDevice ? normalizeNumber(rawNumber) : String(rawNumber || "").trim();
    if (!number) {
      toast("请输入完整号码（带国家码），或先在设置里确认 SIM 归属");
      return;
    }
    const device = dialDevice();
    const host = (device && device.sip_host) || S.web.host || Object.keys(S.uas)[0];
    const entry = S.uas[host] || (useDevice ? null : Object.values(S.uas).find((item) => item.registered));
    if (!entry || !entry.registered) {
      toast(`语音节点 ${host || "未配置"} 未连接，请稍后再试`);
      return;
    }
    const target = "sip:" + number + "@" + entry.host;
    const options = {
      mediaConstraints: { audio: true, video: false },
      pcConfig: iceConfig(),
      extraHeaders: useDevice && device ? ["X-SimVoice-Device: " + device.id] : [],
    };
    try {
      unlockAudio();
      const session = entry.ua.call(target, options);
      S.session = session;
      S.callStartedAt = Date.now();
      hookSession(session);
      showCallOverlay("outgoing", number);
      $("call-state").textContent = "正在呼叫…";
      armCallWatchdog();
    } catch (error) {
      toast("无法拨号：" + (error.message || "未知错误"));
    }
  }

  function hangup() {
    if (!S.session) { closeCall(); return; }
    try { S.session.terminate(); } catch (_) {}
    setTimeout(() => { if (S.callPhase !== "idle") closeCall(); }, 800);
  }

  function toggleMute() {
    if (!S.session) return;
    S.muted = !S.muted;
    try {
      if (S.muted) S.session.mute();
      else S.session.unmute();
    } catch (_) {}
    setMuteButton();
  }

  // ------------------------------------------------------------ 事件绑定

  function bindEvents() {
    for (const node of document.querySelectorAll("[data-icon]")) node.innerHTML = ICON[node.dataset.icon];
    $("call-keypad").innerHTML = ["1", "2", "3", "4", "5", "6", "7", "8", "9", "*", "0", "#"]
      .map((key) => `<button type="button" data-dtmf="${key}">${key}</button>`).join("");
    bindDialPad();

    $("tabbar").addEventListener("click", (event) => {
      const button = event.target.closest("[data-tab]");
      if (button) selectTab(button.dataset.tab);
    });
    $("gear-btn").onclick = openSettings;
    $("action-btn").onclick = () => {
      if (S.tab === "messages") openCompose();
      if (S.tab === "contacts") openContact();
    };
    $("picker-btn").onclick = () => {
      const anchor = $("picker-btn");
      if (S.tab === "dial") {
        const active = dialDevice();
        openMenu(anchor, voiceDevices().map((device) => ({
          label: device.name,
          checked: active && device.id === active.id,
          onPick: () => setActiveDevice(device.id),
        })));
      } else {
        openMenu(anchor, [{ label: "全部 SIM", checked: S.activeDevice === null, onPick: () => setActiveDevice(null) }]
          .concat(S.devices.map((device) => ({
            label: device.name,
            checked: device.id === S.activeDevice,
            onPick: () => setActiveDevice(device.id),
          }))));
      }
    };
    $("messages-list").addEventListener("click", (event) => {
      const row = event.target.closest("[data-number]");
      if (row) openConversation(row.dataset.number);
    });
    $("calls-scope").addEventListener("click", (event) => {
      const button = event.target.closest("[data-scope]");
      if (!button) return;
      S.callScope = button.dataset.scope;
      for (const node of $("calls-scope").children) node.classList.toggle("on", node === button);
      renderCalls();
    });
    $("calls-list").addEventListener("click", (event) => {
      const button = event.target.closest("[data-action]");
      const row = event.target.closest("[data-id]");
      if (!button || !row) return;
      const call = S.calls.find((item) => item.id === row.dataset.id);
      if (!call) return;
      // 和 App 一样：点行回拨；没连接时打开详情。
      if (button.dataset.action === "info" || !sipReady()) openCallDetail(call);
      else startCall(displayNumber(call.number, call.device_id));
    });
    $("contacts-list").addEventListener("click", (event) => {
      const row = event.target.closest("[data-number]");
      if (!row) return;
      const item = S.contacts.find((contact) => contact.number === row.dataset.number);
      if (item) openContact(item.number, item.name);
    });
    $("voice-list").addEventListener("click", (event) => {
      const row = event.target.closest("[data-id]");
      if (row) openVoice(row.dataset.id);
    });

    $("answer-btn").onclick = answerCall;
    $("reject-btn").onclick = hangup;
    $("hangup-btn").onclick = hangup;
    $("mute-btn").onclick = toggleMute;
    $("keypad-btn").onclick = () => {
      const wrap = $("call-keypad-wrap");
      wrap.hidden = !wrap.hidden;
      $("keypad-btn").querySelector("small").textContent = wrap.hidden ? "键盘" : "隐藏键盘";
      if (wrap.hidden) $("call-digits").innerHTML = "&nbsp;";
    };
    $("call-keypad").addEventListener("click", (event) => {
      const button = event.target.closest("[data-dtmf]");
      if (!button || !S.session) return;
      try { S.session.sendDTMF(button.dataset.dtmf); } catch (_) {}
      const digits = $("call-digits");
      const shown = digits.textContent.trim();
      if (shown.length < 40) digits.textContent = shown + button.dataset.dtmf;
    });

    document.addEventListener("visibilitychange", clearUnreadIfSeen);
    window.addEventListener("focus", clearUnreadIfSeen);
  }

  // 关掉页面：注销 SIP，释放媒体。不在后台保留任何连接。
  window.addEventListener("pagehide", () => {
    if (S.session) { try { S.session.terminate(); } catch (_) {} }
    for (const entry of Object.values(S.uas)) { try { entry.ua.stop(); } catch (_) {} }
  });

  bindEvents();
  if (S.token) {
    boot().catch((error) => {
      toast(error.message || "加载失败");
      if (!S.token) showLogin();
    });
  } else {
    showLogin();
  }
})();
