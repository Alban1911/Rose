/**
 * @name Rose-SettingsPanel
 * @author Rose Team
 * @description Settings panel for Rose
 * @link https://github.com/FlorentTariolle/ROSE-SettingsPanel
 */
(function initSettingsPanel() {
  const LOG_PREFIX = "[Rose-SettingsPanel]";
  const DISCORD_INVITE_URL = "https://discord.com/invite/roseskins";
  const KOFI_URL = "https://ko-fi.com/roseapp";
  const GITHUB_URL = "https://github.com/Alban1911/Rose";

  const PANEL_ID = "rose-settings-panel";
  const FLYOUT_ID = "rose-settings-flyout";

  // Rose's menu language (ROSE-I18n); English until it has loaded
  const t = (text, vars) =>
    window.RoseI18n
      ? window.RoseI18n.t(text, vars)
      : text.replace(/\{(\w+)\}/g, (m, k) => (vars && k in vars ? String(vars[k]) : m));
  // A finished English text from Rose (error message...), translated when it is a known one
  const tAny = (text) => (window.RoseI18n ? window.RoseI18n.tAny(text) : text);

  // Codes the language picker shows, like the flags of a language menu
  const LANGUAGE_BADGES = {
    en: "GB", fr: "FR", de: "DE", es_ES: "ES", es_MX: "MX", pt_BR: "BR", it: "IT",
    pl: "PL", ro: "RO", hu: "HU", cs: "CZ", el: "GR", ru: "RU", tr: "TR", ar: "AE",
    ja: "JP", ko: "KR", zh_CN: "CN", zh_TW: "TW", th: "TH", vi: "VN", id: "ID",
  };
  const languageBadge = (language) => LANGUAGE_BADGES[language] || String(language || "").slice(0, 2).toUpperCase();

  /**
   * Escape HTML special characters to prevent XSS (CWE-79)
   * @param {string} str - String to escape
   * @returns {string} Escaped string safe for innerHTML
   */
  function escapeHtml(str) {
    if (typeof str !== 'string') return str;
    return str
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#039;');
  }

  let bridge = null;

  function waitForBridge() {
    return new Promise((resolve, reject) => {
      const timeout = 10000;
      const interval = 50;
      let elapsed = 0;
      const check = () => {
        if (window.__roseBridge) return resolve(window.__roseBridge);
        elapsed += interval;
        if (elapsed >= timeout) return reject(new Error("Bridge not available"));
        setTimeout(check, interval);
      };
      check();
    });
  }

  // Injection threshold range (seconds), as Rose enforces it (config.py): a
  // skin or a custom mod changed after the threshold is ignored. The threshold
  // leaves the client time to confirm the base skin Rose forces before the
  // game starts.
  const THRESHOLD_MIN_S = 0.35;
  const THRESHOLD_MAX_S = 2.0;
  const THRESHOLD_DEFAULT_S = 0.5;

  let settingsPanel = null;
  let currentSettings = {
    threshold: THRESHOLD_DEFAULT_S,
    autostart: false,
    hideEmptyCategories: false,
    gamePath: "",
    gamePathValid: false,
    version: "",
  };
  let pathValidationTimeout = null;

  function getCSSRules() {
    return `
    @keyframes roseWarningPulse {
      0%   { filter: drop-shadow(0 0 0 rgba(255, 70, 70, 0.00)) drop-shadow(0 0 0 rgba(255, 70, 70, 0.00)); opacity: 0.95; }
      50%  { filter: drop-shadow(0 0 6px rgba(255, 70, 70, 0.90)) drop-shadow(0 0 12px rgba(255, 70, 70, 0.45)); opacity: 1.00; }
      100% { filter: drop-shadow(0 0 0 rgba(255, 70, 70, 0.00)) drop-shadow(0 0 0 rgba(255, 70, 70, 0.00)); opacity: 0.95; }
    }

    .rose-warning-glow {
      animation: roseWarningPulse 1.35s ease-in-out infinite;
      will-change: filter, opacity;
    }

    /* Troubleshooting button with errors: the whole button glows red */
    @keyframes roseTroubleshootGlow {
      0%, 100% { box-shadow: 0 0 4px 0 rgba(232, 70, 70, 0.45), inset 0 0 6px rgba(232, 70, 70, 0.20); }
      50%      { box-shadow: 0 0 12px 2px rgba(232, 70, 70, 0.85), inset 0 0 10px rgba(232, 70, 70, 0.35); }
    }

    #troubleshoot-button.rose-troubleshoot-alert {
      display: block;
      animation: roseTroubleshootGlow 1.6s ease-in-out infinite;
    }

    @font-face {
      font-family: "Beaufort for LOL";
      src: url("http://127.0.0.1:${window.__roseBridge ? window.__roseBridge.port : 50000}/asset/BeaufortforLOL-Regular.ttf") format("truetype");
      font-weight: normal;
      font-style: normal;
      font-display: swap;
    }
    
    @font-face {
      font-family: "Beaufort for LOL";
      src: url("http://127.0.0.1:${window.__roseBridge ? window.__roseBridge.port : 50000}/asset/BeaufortforLOL-Bold.ttf") format("truetype");
      font-weight: bold;
      font-style: normal;
      font-display: swap;
    }

    /* Diagnostics / Troubleshooting dialog scrollbar (avoid native Windows scrollbar look) */
    #rose-diagnostics-body {
      scrollbar-width: thin;
      scrollbar-color: #463714 rgba(0, 0, 0, 0.25);
    }

    #rose-diagnostics-body::-webkit-scrollbar {
      width: 10px;
    }

    #rose-diagnostics-body::-webkit-scrollbar:horizontal {
      display: none !important;
      height: 0 !important;
    }

    #rose-diagnostics-body::-webkit-scrollbar-track {
      background: rgba(0, 0, 0, 0.25);
      border-left: 1px solid rgba(70, 55, 20, 0.55);
    }

    #rose-diagnostics-body::-webkit-scrollbar-thumb {
      background: linear-gradient(to bottom, rgba(200, 155, 60, 0.22), rgba(70, 55, 20, 0.85));
      border: 1px solid rgba(70, 55, 20, 0.95);
      border-radius: 10px;
      min-height: 28px;
    }

    #rose-diagnostics-body::-webkit-scrollbar-thumb:hover {
      background: linear-gradient(to bottom, rgba(200, 155, 60, 0.32), rgba(70, 55, 20, 0.95));
    }

    #rose-diagnostics-body::-webkit-scrollbar-corner {
      background: transparent;
    }
    
    #${PANEL_ID} {
      position: fixed;
      top: 0;
      left: 0;
      width: 100%;
      height: 100%;
      z-index: 10000;
      pointer-events: none;
    }
    
    #${PANEL_ID} .flyout-container {
      pointer-events: all;
    }
    
    lol-uikit-flyout-frame#${FLYOUT_ID},
    #${FLYOUT_ID} {
      min-width: 360px !important;
      max-width: 400px !important;
      background: transparent !important;
      background-color: transparent !important;
      background-image: none !important;
      border-radius: 0 !important;
      padding: 0 !important;
      color: #cdbe91;
      font-family: "Beaufort for LOL", serif;
      display: flex !important;
      flex-direction: column !important;
      align-items: center !important;
      box-shadow: none !important;
      border: none !important;
      margin: 0 !important;
      overflow: visible !important;
      transform-origin: top center !important;
    }
    
    lol-uikit-flyout-frame#${FLYOUT_ID}::before,
    lol-uikit-flyout-frame#${FLYOUT_ID}::after,
    #${FLYOUT_ID}::before,
    #${FLYOUT_ID}::after {
      display: none !important;
      background: none !important;
      background-color: transparent !important;
      background-image: none !important;
      content: none !important;
    }
    
    lol-uikit-flyout-frame#${FLYOUT_ID} lc-flyout-content,
    lol-uikit-flyout-frame#${FLYOUT_ID} .lc-flyout-content,
    #${FLYOUT_ID} lc-flyout-content,
    #${FLYOUT_ID} .lc-flyout-content {
      background: #010a13 !important;
      background-color: #010a13 !important;
      background-image: none !important;
      border-radius: 0 !important;
      padding: 20px !important;
      width: 100% !important;
      box-sizing: border-box !important;
      border: none !important;
      box-shadow: 0 4px 12px rgba(0, 0, 0, 0.5) !important;
      margin: 0 !important;
    }
    
    #${FLYOUT_ID} .settings-title {
      font-size: 18px;
      font-weight: bold !important;
      margin-bottom: 12px;
      color: #c8aa6e;
      text-align: center;
      width: 100%;
    }
    
    #${FLYOUT_ID} .settings-section {
      margin-bottom: 12px;
      width: 100%;
    }
    
    #${FLYOUT_ID} .settings-label {
      display: block;
      margin-bottom: 8px;
      font-size: 14px;
      color: #cdbe91;
    }
    
    #${FLYOUT_ID} .settings-value {
      display: inline-block;
      margin-left: 10px;
      font-size: 14px;
      color: #c8aa6e;
      min-width: 50px;
    }

    #${FLYOUT_ID} .rose-tooltip-wrapper {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      position: relative;
      margin-right: 8px;
      top: 3px;
    }

    #${FLYOUT_ID} .rose-tooltip-icon {
      width: 14px;
      height: 14px;
      background-image: url("http://127.0.0.1:${window.__roseBridge ? window.__roseBridge.port : 50000}/asset/tooltip.png");
      background-size: contain;
      background-repeat: no-repeat;
      background-position: center;
      opacity: 0.85;
      cursor: help;
      border: none;
      padding: 0;
      margin: 0;
      outline: none;
      background-color: transparent;
    }

    #${FLYOUT_ID} .rose-tooltip-icon:hover {
      opacity: 1;
    }

    #${FLYOUT_ID} .rose-tooltip-icon:focus-visible {
      outline: 1px solid #c8aa6e;
      outline-offset: 2px;
      border-radius: 3px;
    }

    /* Tooltip bubble is rendered globally (outside flyout) */
    #rose-global-tooltip {
      position: fixed;
      left: 0;
      top: 0;
      width: 340px;
      max-width: 340px;
      box-sizing: border-box;
      padding: 10px 12px;
      background: #0b1a2a;
      border: 1px solid #5c5b56;
      color: #cdbe91;
      font-size: 12px;
      line-height: 1.35;
      white-space: pre-line;
      text-align: justify;
      text-justify: inter-word;
      box-shadow: 0 10px 28px rgba(0, 0, 0, 0.65);
      opacity: 0;
      visibility: hidden;
      transform: translateY(2px);
      transition: opacity 0.12s ease, transform 0.12s ease;
      z-index: 100050;
      pointer-events: none;
      font-family: "Beaufort for LOL", serif;
    }

    #rose-global-tooltip[data-show="true"] {
      opacity: 1;
      visibility: visible;
      transform: translateY(0px);
    }

    #rose-global-tooltip::after {
      content: "";
      position: absolute;
      left: var(--rose-tooltip-arrow-x, 50%);
      transform: translateX(-50%);
      width: 0;
      height: 0;
      border-left: 7px solid transparent;
      border-right: 7px solid transparent;
    }

    #rose-global-tooltip::before {
      content: "";
      position: absolute;
      left: var(--rose-tooltip-arrow-x, 50%);
      transform: translateX(-50%);
      width: 0;
      height: 0;
      border-left: 8px solid transparent;
      border-right: 8px solid transparent;
      z-index: -1;
    }

    /* Tooltip ABOVE the icon (arrow on bottom) */
    #rose-global-tooltip[data-placement="top"]::after {
      top: 100%;
      border-top: 7px solid #0b1a2a;
    }

    #rose-global-tooltip[data-placement="top"]::before {
      top: 100%;
      border-top: 8px solid #5c5b56;
      margin-top: 1px;
    }

    /* Tooltip BELOW the icon (arrow on top) */
    #rose-global-tooltip[data-placement="bottom"]::after {
      top: -7px;
      border-bottom: 7px solid #0b1a2a;
    }

    #rose-global-tooltip[data-placement="bottom"]::before {
      top: -8px;
      border-bottom: 8px solid #5c5b56;
      margin-top: -1px;
    }
    
    #${FLYOUT_ID} .settings-slider {
      width: 100%;
      height: 6px;
      background: #3c3c41;
      border-radius: 3px;
      outline: none;
      -webkit-appearance: none;
      margin: 6px 0;
    }
    
    #${FLYOUT_ID} .settings-slider::-webkit-slider-thumb {
      -webkit-appearance: none;
      appearance: none;
      width: 16px;
      height: 16px;
      background: #c8aa6e;
      border-radius: 50%;
      cursor: pointer;
    }
    
    #${FLYOUT_ID} .settings-slider::-moz-range-thumb {
      width: 16px;
      height: 16px;
      background: #c8aa6e;
      border-radius: 50%;
      cursor: pointer;
      border: none;
    }
    
    #${FLYOUT_ID} .settings-checkbox {
      width: 18px;
      height: 18px;
      margin-right: 8px;
      cursor: pointer;
    }
    
    #${FLYOUT_ID} .settings-input {
      width: 100%;
      padding: 8px;
      background: #3c3c41;
      border: 1px solid #5c5b56;
      border-radius: 4px;
      color: #cdbe91;
      font-size: 14px;
      font-family: "Beaufort for LOL", serif;
      box-sizing: border-box;
    }
    
    #${FLYOUT_ID} .settings-input::placeholder {
      font-family: "Beaufort for LOL", serif;
      color: #7d7d7d;
      opacity: 1;
    }
    
    #${FLYOUT_ID} .settings-input::-webkit-input-placeholder {
      font-family: "Beaufort for LOL", serif;
      color: #7d7d7d;
    }
    
    #${FLYOUT_ID} .settings-input::-moz-placeholder {
      font-family: "Beaufort for LOL", serif;
      color: #7d7d7d;
      opacity: 1;
    }
    
    #${FLYOUT_ID} .settings-input:-ms-input-placeholder {
      font-family: "Beaufort for LOL", serif;
      color: #7d7d7d;
    }
    
    #${FLYOUT_ID} .settings-input:focus {
      outline: none;
      border-color: #c8aa6e;
    }
    
    #${FLYOUT_ID} .settings-status {
      display: inline-block;
      margin-left: 8px;
      font-size: 16px;
    }
    
    #${FLYOUT_ID} .settings-button {
      width: 100%;
      padding: 10px;
      background: #0a1428;
      border: 1px solid #c8aa6e;
      border-radius: 4px;
      color: #c8aa6e;
      font-size: 14px;
      font-weight: bold;
      cursor: pointer;
      margin-top: 8px;
      transition: background 0.2s;
    }
    
    #${FLYOUT_ID} .settings-button:hover {
      background: #1a2332;
    }
    
    #${FLYOUT_ID} .settings-links {
      display: flex;
      justify-content: space-between;
      margin-top: 12px;
      padding-top: 12px;
      border-top: 1px solid #3c3c41;
      width: 100%;
    }
    
    #${FLYOUT_ID} form {
      width: 100%;
      display: flex;
      flex-direction: column;
      align-items: center;
    }
    
    #${FLYOUT_ID} .settings-link {
      color: #c8aa6e;
      text-decoration: none;
      font-size: 14px;
      transition: color 0.2s;
    }
    
    #${FLYOUT_ID} .settings-link:hover {
      color: #f0e6d2;
    }
    
    /* Box on the first line of its label, so boxes side by side stay aligned
       when a label wraps (other languages) */
    #${FLYOUT_ID} .settings-checkbox-wrapper {
      display: flex;
      align-items: flex-start;
      margin-top: 8px;
    }
    /* Long labels (other languages) wrap instead of being cut */
    #${FLYOUT_ID} .settings-checkbox-wrapper span {
      min-width: 0;
      padding-top: 1px;
      line-height: 1.2;
      overflow-wrap: anywhere;
    }
    #${FLYOUT_ID} .settings-checkbox-wrapper input {
      flex-shrink: 0;
      margin-top: 0;
    }

    /* Language picker: a code badge in the corner of Settings */
    #${FLYOUT_ID} .rose-language-picker {
      position: absolute;
      top: 50%;
      right: 0;
      transform: translateY(-50%);
      z-index: 5;
    }
    #${FLYOUT_ID} .rose-language-badge {
      display: flex;
      align-items: center;
      gap: 6px;
      height: 22px;
      padding: 0 8px;
      background: #1e2328;
      border: 1px solid #785a28;
      color: #cdbe91;
      font-family: "Beaufort for LOL", serif;
      font-size: 11px;
      font-weight: 700;
      letter-spacing: 0.1em;
      cursor: pointer;
      transition: border-color 0.2s, color 0.2s;
    }
    #${FLYOUT_ID} .rose-language-badge::after {
      content: "";
      width: 4px;
      height: 4px;
      border-right: 1px solid currentColor;
      border-bottom: 1px solid currentColor;
      transform: translateY(-2px) rotate(45deg);
    }
    #${FLYOUT_ID} .rose-language-badge:hover,
    #${FLYOUT_ID} .rose-language-picker.open .rose-language-badge {
      border-color: #c8aa6e;
      color: #f0e6d2;
    }
    /* The list opens in <body>, above the Settings panel (z-index 10000-10001) */
    .rose-language-menu {
      position: fixed;
      z-index: 10050;
      width: 230px;
      max-height: 300px;
      overflow-y: auto;
      padding: 4px 0;
      background: #010a13;
      border: 1px solid #785a28;
      box-shadow: 0 6px 18px rgba(0, 0, 0, 0.7);
      box-sizing: border-box;
    }
    .rose-language-menu::-webkit-scrollbar {
      width: 6px;
    }
    .rose-language-menu::-webkit-scrollbar-thumb {
      background: #785a28;
    }
    .rose-language-menu .rose-language-item {
      display: flex;
      align-items: center;
      gap: 10px;
      padding: 6px 12px;
      color: #a09b8c;
      font-family: "Beaufort for LOL", serif;
      font-size: 12px;
      text-align: left;
      cursor: pointer;
    }
    .rose-language-menu .rose-language-item:hover {
      background: rgba(200, 170, 110, 0.1);
      color: #f0e6d2;
    }
    .rose-language-menu .rose-language-item.selected {
      background: rgba(200, 170, 110, 0.16);
      color: #f0e6d2;
    }
    .rose-language-menu .rose-language-code {
      flex: 0 0 34px;
      color: #c8aa6e;
      font-size: 10px;
      font-weight: 700;
      letter-spacing: 0.1em;
    }
    
    /* Style for the "Add custom mods" dropdown button - match League UI button styling */
    #add-custom-mods-dropdown {
      background: #1E2328 !important;
      background-color: #1E2328 !important;
      color: #c8aa6e !important;
      font-family: "Beaufort for LOL", serif !important;
      pointer-events: all !important;
      position: relative !important;
      display: flex !important;
      align-items: center !important;
      justify-content: center !important;
      box-sizing: border-box !important;
      min-width: 90px !important;
      height: 100% !important;
      min-height: 32px !important;
      cursor: pointer !important;
      -webkit-user-select: none !important;
      text-align: center !important;
      transition: background 0.2s !important;
      z-index: 10003 !important;
    }
    
    /* Ensure dropdown menu appears above other elements */
    #add-custom-mods-dropdown[class*="active"],
    #add-custom-mods-dropdown.active {
      z-index: 10003 !important;
    }
    
    /* Dropdown menu options container */
    #add-custom-mods-dropdown ~ *,
    #add-custom-mods-dropdown .lol-uikit-dropdown-menu,
    #add-custom-mods-dropdown [role="listbox"] {
      z-index: 10003 !important;
    }
    
    /* Remove any blue colors or unwanted backgrounds from child elements, but keep dropdown background */
    #add-custom-mods-dropdown > * {
      background: transparent !important;
      background-color: transparent !important;
    }
    
    /* Ensure dropdown itself and pseudo-elements maintain background */
    #add-custom-mods-dropdown,
    #add-custom-mods-dropdown::before,
    #add-custom-mods-dropdown::after {
      background: #1E2328 !important;
      background-color: #1E2328 !important;
      background-image: none !important;
      opacity: 1 !important;
    }
    
    /* Hover effect - no transparency */
    #add-custom-mods-dropdown:hover,
    #add-custom-mods-dropdown:hover::before,
    #add-custom-mods-dropdown:hover::after {
      background: #1E2328 !important;
      background-color: #1E2328 !important;
      opacity: 1 !important;
    }
    
    /* Remove focus/active blue colors and shining effects */
    #add-custom-mods-dropdown:focus,
    #add-custom-mods-dropdown:active,
    #add-custom-mods-dropdown:focus-visible,
    #add-custom-mods-dropdown:focus-within {
      background: #1E2328 !important;
      background-color: #1E2328 !important;
      outline: none !important;
      box-shadow: none !important;
      border: none !important;
    }
    
    /* Remove any glow or shine effects */
    #add-custom-mods-dropdown:focus::before,
    #add-custom-mods-dropdown:focus::after,
    #add-custom-mods-dropdown:active::before,
    #add-custom-mods-dropdown:active::after {
      display: none !important;
      box-shadow: none !important;
    }
    
    /* Remove all glow effects including filters, transforms, and shadows */
    #add-custom-mods-dropdown:focus,
    #add-custom-mods-dropdown:active,
    #add-custom-mods-dropdown:focus-visible,
    #add-custom-mods-dropdown:focus-within,
    #add-custom-mods-dropdown:focus *,
    #add-custom-mods-dropdown:active * {
      filter: none !important;
      -webkit-filter: none !important;
      transform: none !important;
      -webkit-transform: none !important;
      box-shadow: none !important;
      text-shadow: none !important;
      outline: none !important;
      border-color: transparent !important;
    }
    
    /* Blur focus after click */
    #add-custom-mods-dropdown {
      outline: none !important;
    }
    
    /* Don't center dropdown menu options */
    #add-custom-mods-dropdown .framed-dropdown-type {
      text-align: left !important;
    }
    
    /* Hide placeholder option from dropdown menu (but keep it for header display) */
    #add-custom-mods-dropdown[class*="active"] .placeholder-option,
    #add-custom-mods-dropdown.active .placeholder-option {
      display: none !important;
    }
    
    /* Force placeholder to always be selected for display */
    #add-custom-mods-dropdown .placeholder-option {
      display: block !important;
    }
    
    /* Ensure placeholder text is always shown in header */
    #add-custom-mods-dropdown:not([class*="active"]) .placeholder-option {
      display: block !important;
    }
    
    /* Hide checkmark icons in dropdown */
    #add-custom-mods-dropdown lol-uikit-dropdown-option::after,
    #add-custom-mods-dropdown lol-uikit-dropdown-option::before,
    #add-custom-mods-dropdown .framed-dropdown-type::after,
    #add-custom-mods-dropdown .framed-dropdown-type::before,
    #add-custom-mods-dropdown lol-uikit-dropdown-option [class*="check"],
    #add-custom-mods-dropdown lol-uikit-dropdown-option [class*="icon"],
    #add-custom-mods-dropdown lol-uikit-dropdown-option [class*="selected"] {
      display: none !important;
      visibility: hidden !important;
      opacity: 0 !important;
    }
    
    /* Override :host .ui-dropdown color to match button contrast */
    #add-custom-mods-dropdown .ui-dropdown {
      color: #CDBE91 !important;
      font-size: 12px !important;
      font-weight: normal !important;
      line-height: 16px !important;
      letter-spacing: 0.025em !important;
      -webkit-font-smoothing: subpixel-antialiased !important;
    }
    
    /* Target shadow DOM content via part or direct selector */
    #add-custom-mods-dropdown::part(content),
    #add-custom-mods-dropdown .ui-dropdown-current-content,
    #add-custom-mods-dropdown .ui-dropdown-current-content.shadow {
      color: #CDBE91 !important;
    }

    /* Manage custom mods dropdown - same visual style as add-custom-mods-dropdown */
    #manage-custom-mods-dropdown {
      background: #1E2328 !important;
      background-color: #1E2328 !important;
      color: #c8aa6e !important;
      font-family: "Beaufort for LOL", serif !important;
      pointer-events: all !important;
      position: relative !important;
      display: flex !important;
      align-items: center !important;
      justify-content: center !important;
      box-sizing: border-box !important;
      min-width: 90px !important;
      height: 100% !important;
      min-height: 32px !important;
      cursor: pointer !important;
      -webkit-user-select: none !important;
      text-align: center !important;
      transition: background 0.2s !important;
      z-index: 10001 !important;
      outline: none !important;
    }
    #manage-custom-mods-dropdown[class*="active"],
    #manage-custom-mods-dropdown.active {
      z-index: 10003 !important;
    }
    #manage-custom-mods-dropdown ~ *,
    #manage-custom-mods-dropdown .lol-uikit-dropdown-menu,
    #manage-custom-mods-dropdown [role="listbox"] {
      z-index: 10003 !important;
    }
    #manage-custom-mods-dropdown,
    #manage-custom-mods-dropdown::before,
    #manage-custom-mods-dropdown::after {
      background: #1E2328 !important;
      background-color: #1E2328 !important;
      background-image: none !important;
      opacity: 1 !important;
    }

    /* -- Manage custom mods: the warning of mods to refresh */
    #manage-custom-mods-dropdown .rose-refresh-option {
      display: none !important;
    }
    #manage-custom-mods-dropdown.rose-has-refresh .rose-refresh-option {
      display: block !important;
      color: #f0b232 !important;
    }
    #rose-manage-refresh-badge {
      display: none;
      position: absolute;
      top: -8px;
      right: -8px;
      z-index: 2;
      min-width: 18px;
      height: 18px;
      padding: 0 5px;
      box-sizing: border-box;
      border-radius: 9px;
      background: #f0b232;
      box-shadow: 0 0 0 2px #010a13, 0 0 8px rgba(240, 178, 50, 0.6);
      color: #1e2328;
      font-family: "LoL Display", "Spiegel", sans-serif;
      font-size: 11px;
      font-weight: 700;
      line-height: 18px;
      text-align: center;
      pointer-events: none;
    }

    /* -- Manage custom mods: the lists */
    .rose-manage-dialog .dialog-header {
      margin-bottom: 0;
      padding-bottom: 14px;
      border-bottom: 1px solid transparent;
      border-image: linear-gradient(to right, transparent, #785a28 20%, #c8aa6e 50%, #785a28 80%, transparent) 1;
    }
    .rose-manage-dialog .dialog-title-wrapper {
      font-size: 16px;
      font-weight: 700;
      letter-spacing: 0.075em;
      text-transform: uppercase;
      color: #f0e6d2;
    }
    .rose-manage-list {
      max-height: 60vh;
      margin-top: 6px;
      padding-right: 4px;
      overflow-x: hidden;
      overflow-y: auto;
    }
    .rose-manage-list::-webkit-scrollbar {
      width: 6px;
    }
    .rose-manage-list::-webkit-scrollbar-thumb {
      background: #785a28;
      border-radius: 3px;
    }
    .rose-manage-list::-webkit-scrollbar-thumb:hover {
      background: #c8aa6e;
    }
    .rose-manage-empty {
      padding: 28px 20px;
      color: #a09b8c;
      font-family: "Beaufort for LOL", serif;
      text-align: center;
    }
    .mod-manage-toolbar {
      position: sticky;
      top: 0;
      z-index: 1;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      padding: 10px 12px;
      background: #010a13;
      border-bottom: 1px solid rgba(120, 90, 40, 0.6);
    }
    .mod-manage-select-all {
      display: flex;
      align-items: center;
      gap: 8px;
      color: #a09b8c;
      font-size: 12px;
      letter-spacing: 0.025em;
      cursor: pointer;
    }
    .mod-manage-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      min-height: 56px;
      padding: 8px 12px;
      box-sizing: border-box;
      border-bottom: 1px solid rgba(120, 90, 40, 0.25);
      border-left: 2px solid transparent;
      transition: background 0.15s ease, border-color 0.15s ease;
    }
    .mod-manage-row:hover {
      background: rgba(200, 170, 110, 0.07);
      border-left-color: #c8aa6e;
    }
    .mod-manage-row.needs-refresh {
      border-left-color: #f0b232;
      background: rgba(240, 178, 50, 0.05);
    }
    .mod-manage-row.is-missing .mod-manage-name,
    .mod-manage-row.is-missing .mod-manage-thumb {
      opacity: 0.5;
    }
    .mod-manage-info {
      display: flex;
      align-items: center;
      gap: 12px;
      flex: 1 1 auto;
      min-width: 0;
    }
    .mod-manage-check {
      flex: 0 0 auto;
      cursor: pointer;
    }
    .mod-manage-thumb {
      flex: 0 0 40px;
      width: 40px;
      height: 40px;
      object-fit: cover;
      border-radius: 50%;
      border: 1px solid #785a28;
      box-shadow: 0 0 0 1px #010a13 inset;
    }
    .mod-manage-text {
      display: flex;
      flex-direction: column;
      gap: 2px;
      min-width: 0;
    }
    .mod-manage-name {
      overflow: hidden;
      color: #f0e6d2;
      font-family: "Beaufort for LOL", serif;
      font-size: 14px;
      font-weight: 700;
      letter-spacing: 0.025em;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .mod-manage-kind {
      color: #a09b8c;
      font-size: 11px;
      line-height: 14px;
    }
    .mod-refresh-tag {
      align-self: flex-start;
      color: #f0b232;
      font-size: 11px;
      font-weight: 700;
      letter-spacing: 0.05em;
      line-height: 14px;
      text-transform: uppercase;
    }
    .mod-manage-actions {
      display: flex;
      align-items: center;
      gap: 6px;
      flex: 0 0 auto;
    }
    .mod-refresh-button {
      flex: 0 0 auto;
      background: rgba(240, 178, 50, 0.1);
      border: 1px solid rgba(240, 178, 50, 0.7);
      border-radius: 2px;
      color: #f0b232;
      font-family: "Beaufort for LOL", serif;
      font-size: 11px;
      font-weight: 700;
      letter-spacing: 0.075em;
      text-transform: uppercase;
      padding: 6px 12px;
      cursor: pointer;
      transition: background 0.2s, border-color 0.2s, color 0.2s;
    }
    .mod-refresh-button:hover:not(:disabled) {
      background: rgba(240, 178, 50, 0.22);
      border-color: #f0b232;
      color: #ffd980;
    }
    .mod-refresh-button:disabled {
      opacity: 0.45;
      cursor: default;
    }
    .mods-refresh-banner {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      padding: 12px;
      border-bottom: 1px solid rgba(120, 90, 40, 0.6);
    }
    .mods-refresh-banner-text {
      color: #f0e6d2;
      font-size: 13px;
      line-height: 18px;
    }
    .mods-refresh-note {
      padding: 8px 12px 0;
      color: #a09b8c;
      font-size: 11px;
      line-height: 14px;
    }

    /* Delete button in the manage-mods list rows */
    #${FLYOUT_ID} .mod-delete-button,
    .mod-delete-button {
      flex: 0 0 auto;
      background: transparent;
      border: 1px solid rgba(255, 107, 107, 0.5);
      border-radius: 2px;
      color: #ff6b6b;
      font-family: "Beaufort for LOL", serif;
      font-size: 11px;
      font-weight: 700;
      letter-spacing: 0.075em;
      text-transform: uppercase;
      padding: 6px 12px;
      cursor: pointer;
      transition: background 0.2s, border-color 0.2s, color 0.2s;
    }
    .mod-delete-button:hover:not(:disabled) {
      background: rgba(255, 107, 107, 0.15);
      border-color: #ff6b6b;
      color: #ff8f8f;
    }
    .mod-delete-button:disabled {
      opacity: 0.5;
      cursor: default;
    }

    /* Save button in the rename-mod dialog */
    .mod-save-button {
      flex: 0 0 auto;
      background: transparent;
      border: 1px solid rgba(94, 184, 108, 0.5);
      border-radius: 3px;
      color: #5eb86c;
      font-family: "Beaufort for LOL", serif;
      font-size: 12px;
      padding: 6px 14px;
      cursor: pointer;
      transition: background 0.2s, border-color 0.2s, color 0.2s;
    }
    .mod-save-button:hover:not(:disabled) {
      background: rgba(94, 184, 108, 0.15);
      border-color: #5eb86c;
      color: #8fd89a;
    }

    /* Rename button in the manage-mods list rows */
    .mod-rename-button {
      flex: 0 0 auto;
      background: transparent;
      border: 1px solid rgba(200, 170, 110, 0.5);
      border-radius: 2px;
      color: #c8aa6e;
      font-family: "Beaufort for LOL", serif;
      font-size: 11px;
      font-weight: 700;
      letter-spacing: 0.075em;
      text-transform: uppercase;
      padding: 6px 12px;
      cursor: pointer;
      transition: background 0.2s, border-color 0.2s, color 0.2s;
    }
    .mod-rename-button:hover:not(:disabled) {
      background: rgba(200, 170, 110, 0.15);
      border-color: #c8aa6e;
      color: #f0e6d2;
    }
    .mod-rename-button:disabled {
      opacity: 0.5;
      cursor: default;
    }
    #manage-custom-mods-dropdown > * {
      background: transparent !important;
      background-color: transparent !important;
    }
    #manage-custom-mods-dropdown:focus,
    #manage-custom-mods-dropdown:active,
    #manage-custom-mods-dropdown:focus-visible,
    #manage-custom-mods-dropdown:focus-within,
    #manage-custom-mods-dropdown:focus *,
    #manage-custom-mods-dropdown:active * {
      filter: none !important;
      -webkit-filter: none !important;
      transform: none !important;
      -webkit-transform: none !important;
      box-shadow: none !important;
      text-shadow: none !important;
      outline: none !important;
      border-color: transparent !important;
    }
    #manage-custom-mods-dropdown .framed-dropdown-type {
      text-align: left !important;
    }
    #manage-custom-mods-dropdown lol-uikit-dropdown-option.rose-empty-category {
      display: none !important;
    }
    #manage-custom-mods-dropdown .rose-no-mods-option {
      display: none !important;
    }
    #manage-custom-mods-dropdown.rose-no-mods .rose-no-mods-option {
      display: block !important;
      color: #a09b8c !important;
      cursor: default !important;
    }
    #manage-custom-mods-dropdown[class*="active"] .placeholder-option,
    #manage-custom-mods-dropdown.active .placeholder-option {
      display: none !important;
    }
    #manage-custom-mods-dropdown .placeholder-option {
      display: block !important;
    }
    #manage-custom-mods-dropdown lol-uikit-dropdown-option::after,
    #manage-custom-mods-dropdown lol-uikit-dropdown-option::before,
    #manage-custom-mods-dropdown .framed-dropdown-type::after,
    #manage-custom-mods-dropdown .framed-dropdown-type::before,
    #manage-custom-mods-dropdown lol-uikit-dropdown-option [class*="check"],
    #manage-custom-mods-dropdown lol-uikit-dropdown-option [class*="icon"],
    #manage-custom-mods-dropdown lol-uikit-dropdown-option [class*="selected"] {
      display: none !important;
      visibility: hidden !important;
      opacity: 0 !important;
    }
    #manage-custom-mods-dropdown .ui-dropdown {
      color: #CDBE91 !important;
      font-size: 12px !important;
      font-weight: normal !important;
      line-height: 16px !important;
      letter-spacing: 0.025em !important;
      -webkit-font-smoothing: subpixel-antialiased !important;
    }
    #manage-custom-mods-dropdown::part(content),
    #manage-custom-mods-dropdown .ui-dropdown-current-content,
    #manage-custom-mods-dropdown .ui-dropdown-current-content.shadow {
      color: #CDBE91 !important;
    }


    /* Add Custom Mods Dialog Styles */
    #add-custom-mods-dialog,
    #champion-selection-dialog,
    #skin-selection-dialog {
      position: fixed;
      top: 0;
      left: 0;
      width: 100%;
      height: 100%;
      z-index: 10001;
      background: rgba(0, 0, 0, 0.5);
      display: flex;
      align-items: center;
      justify-content: center;
    }

    #add-custom-mods-dialog .backdrop,
    #champion-selection-dialog .backdrop,
    #skin-selection-dialog .backdrop {
      position: fixed;
      top: 0;
      left: 0;
      width: 100%;
      height: 100%;
      z-index: 10001;
      background: rgba(0, 0, 0, 0.5);
      pointer-events: all;
    }

    
    #add-custom-mods-flyout,
    #champion-selection-flyout,
    #skin-selection-flyout {
      min-width: 600px !important;
      max-width: 800px !important;
      background: transparent !important;
      background-color: transparent !important;
      background-image: none !important;
      border-radius: 0 !important;
      padding: 0 !important;
      color: #cdbe91;
      font-family: "Beaufort for LOL", serif;
      display: flex !important;
      flex-direction: column !important;
      align-items: center !important;
      box-shadow: none !important;
      border: none !important;
      margin: 0 !important;
      overflow: visible !important;
      overflow-x: hidden !important;
      overflow-y: hidden !important;
    }

    #skin-selection-flyout {
      min-width: 700px !important;
    }

    #champion-selection-flyout::-webkit-scrollbar,
    #skin-selection-flyout::-webkit-scrollbar,
    #champion-selection-dialog::-webkit-scrollbar,
    #skin-selection-dialog::-webkit-scrollbar {
      display: none !important;
      width: 0 !important;
      height: 0 !important;
    }
    
    #champion-selection-flyout *::-webkit-scrollbar,
    #skin-selection-flyout *::-webkit-scrollbar {
      display: none !important;
      width: 0 !important;
      height: 0 !important;
    }
    
    #add-custom-mods-flyout lc-flyout-content,
    #add-custom-mods-flyout .lc-flyout-content,
    #champion-selection-flyout lc-flyout-content,
    #champion-selection-flyout .lc-flyout-content,
    #skin-selection-flyout lc-flyout-content,
    #skin-selection-flyout .lc-flyout-content {
      overflow-x: hidden !important;
    }
    
    #add-custom-mods-flyout lc-flyout-content,
    #add-custom-mods-flyout .lc-flyout-content,
    #champion-selection-flyout lc-flyout-content,
    #champion-selection-flyout .lc-flyout-content,
    #skin-selection-flyout lc-flyout-content,
    #skin-selection-flyout .lc-flyout-content {
      background: #010a13 !important;
      background-color: #010a13 !important;
      background-image: none !important;
      border-radius: 0 !important;
      padding: 20px !important;
      width: 100% !important;
      box-sizing: border-box !important;
      border: 1px solid #c8aa6e !important;
      box-shadow: 0 4px 12px rgba(0, 0, 0, 0.5) !important;
      margin: 0 !important;
      overflow-x: hidden !important;
    }
    
    #champion-selection-dialog,
    #skin-selection-dialog {
      overflow-x: hidden !important;
      overflow-y: hidden !important;
    }
    
    #champion-selection-flyout::-webkit-scrollbar,
    #skin-selection-flyout::-webkit-scrollbar,
    #champion-selection-flyout::-webkit-scrollbar:horizontal,
    #skin-selection-flyout::-webkit-scrollbar:horizontal,
    #champion-selection-dialog::-webkit-scrollbar,
    #skin-selection-dialog::-webkit-scrollbar {
      display: none !important;
      width: 0 !important;
      height: 0 !important;
    }
    
    #add-custom-mods-flyout::before,
    #add-custom-mods-flyout::after {
      display: none !important;
      content: none !important;
    }

    #add-custom-mods-flyout *::before,
    #add-custom-mods-flyout *::after {
      display: none !important;
      content: none !important;
      background: none !important;
      background-image: none !important;
    }
    
    #add-custom-mods-flyout .settings-title,
    #champion-selection-flyout .settings-title,
    #skin-selection-flyout .settings-title {
      font-size: 18px;
      font-weight: bold !important;
      margin-bottom: 12px;
      color: #c8aa6e;
      text-align: center;
      width: 100%;
      position: relative;
      display: flex;
      align-items: center;
      justify-content: center;
    }
    
    .dialog-header {
      display: flex;
      align-items: center;
      justify-content: center;
      width: 100%;
      margin-bottom: 16px;
      position: relative;
    }

    .back-button {
      position: absolute;
      left: 0;
      background: transparent;
      border: none;
      color: #a09b8c;
      width: 32px;
      height: 32px;
      cursor: pointer;
      display: flex;
      align-items: center;
      justify-content: center;
      padding: 0;
      transition: color 0.2s ease;
      flex-shrink: 0;
    }
    .back-button svg {
      width: 20px;
      height: 20px;
      fill: none;
      stroke: currentColor;
      stroke-width: 2;
      stroke-linecap: round;
      stroke-linejoin: round;
    }
    .back-button:hover {
      color: #c8aa6e;
    }
    .back-button:active {
      color: #f0e6d2;
    }
    
    .dialog-title-wrapper {
      flex: 1;
      text-align: center;
      font-size: 18px;
      font-weight: bold;
      color: #c8aa6e;
      font-family: "Beaufort for LOL", serif;
    }
    
    #champion-selection-flyout .champion-search-input,
    #champion-selection-flyout lol-uikit-flat-input.champion-search-input {
      width: 100%;
      margin-bottom: 12px;
    }
    
    #champion-selection-flyout .champion-search-input input,
    #champion-selection-flyout lol-uikit-flat-input.champion-search-input input {
      width: 100%;
      box-sizing: border-box;
    }
    
    #champions-grid-wrapper,
    #skins-list {
      scrollbar-width: none;
    }
    #champions-grid-wrapper::-webkit-scrollbar,
    #skins-list::-webkit-scrollbar {
      display: none;
      width: 0;
      height: 0;
    }

    #champions-grid-wrapper {
      max-height: 45vh;
      margin-top: 12px;
    }
    
    #champions-grid {
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(90px, 1fr));
      gap: 8px;
      padding-right: 8px;
    }

    .champion-card {
      display: flex;
      flex-direction: column;
      align-items: center;
      cursor: pointer;
      padding: 6px;
      border: 1px solid transparent;
      border-radius: 4px;
      transition: border-color 0.2s, background 0.2s;
      background: transparent;
    }
    .champion-card:hover {
      border-color: #c8aa6e;
      background: rgba(200, 170, 110, 0.08);
    }
    .champion-card img {
      width: 60px;
      height: 60px;
      border-radius: 50%;
      border: 2px solid #5b5a56;
      object-fit: cover;
      transition: border-color 0.2s;
    }
    .champion-card:hover img {
      border-color: #c8aa6e;
    }
    .champion-card .champion-name {
      margin-top: 6px;
      font-size: 11px;
      color: #a09b8c;
      text-align: center;
      font-family: "Beaufort for LOL", serif;
      line-height: 1.2;
      max-width: 80px;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .champion-card:hover .champion-name {
      color: #cdbe91;
    }

    #skins-list {
      flex: 1 1 auto;
      min-height: 0;
      max-height: none;
    }

    #skins-list .skins-list-container {
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(150px, 1fr));
      gap: 10px;
      padding-right: 8px;
    }

    .skin-card {
      position: relative;
      height: 280px;
      cursor: pointer;
      border-radius: 4px;
      perspective: 1000px;
      background: transparent;
    }
    .skin-card-inner {
      position: relative;
      width: 100%;
      height: 100%;
      transition: transform 0.45s cubic-bezier(0.2, 0.75, 0.25, 1);
      transform-style: preserve-3d;
    }
    .skin-card.is-flipped .skin-card-inner {
      transform: rotateY(180deg);
    }
    .skin-card-face {
      position: absolute;
      inset: 0;
      display: flex;
      flex-direction: column;
      overflow: hidden;
      border: 1px solid #5b5a56;
      border-radius: 4px;
      background: #1e2328;
      backface-visibility: hidden;
      -webkit-backface-visibility: hidden;
      transition: border-color 0.2s, box-shadow 0.2s;
    }
    .skin-card-front {
      z-index: 2;
    }
    .skin-card-back {
      z-index: 1;
      pointer-events: none;
    }
    .skin-card.is-flipped .skin-card-front {
      z-index: 1;
      pointer-events: none;
    }
    .skin-card.is-flipped .skin-card-back {
      z-index: 2;
      pointer-events: auto;
    }
    .skin-card-front:hover,
    .skin-card-back:hover {
      border-color: #c8aa6e;
      box-shadow: 0 0 8px rgba(200, 170, 110, 0.3);
    }
    .skin-card.selected .skin-card-front,
    .skin-card.selected .skin-card-back {
      border-color: #c8aa6e;
      box-shadow: 0 0 10px rgba(200, 170, 110, 0.55);
      background: #2b2a20;
    }
    .skin-card-back {
      transform: rotateY(180deg);
      padding: 8px;
      box-sizing: border-box;
    }
    .skin-card-front img {
      width: 100%;
      flex: 1 1 auto;
      min-height: 0;
      object-fit: cover;
      display: block;
      background: #0a0a0d;
    }
    .skin-card .skin-name {
      padding: 8px;
      font-size: 12px;
      color: #a09b8c;
      text-align: center;
      font-family: "Beaufort for LOL", serif;
      line-height: 1.3;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .skin-card-front:hover .skin-name {
      color: #cdbe91;
    }
    .skin-chroma-button {
      position: absolute;
      top: 7px;
      right: 7px;
      z-index: 2;
      padding: 4px 7px;
      border: 1px solid rgba(200, 170, 110, 0.8);
      border-radius: 3px;
      background: rgba(10, 10, 13, 0.86);
      color: #c8aa6e;
      cursor: pointer;
      font-family: "Beaufort for LOL", serif;
      font-size: 10px;
      font-weight: bold;
      transition: background 0.2s, color 0.2s, transform 0.2s;
    }
    .skin-chroma-button:hover {
      background: #463714;
      color: #f0e6d2;
      transform: translateY(-1px);
    }
    .skin-card-back-header {
      display: flex;
      align-items: center;
      gap: 5px;
      flex: 0 0 auto;
      min-height: 26px;
      color: #cdbe91;
      font-family: "Beaufort for LOL", serif;
      font-size: 11px;
      font-weight: bold;
    }
    .skin-card-back-close {
      position: relative;
      z-index: 1;
      flex: 0 0 auto;
      min-width: 34px;
      padding: 3px 7px;
      border: 1px solid #5b5a56;
      border-radius: 2px;
      background: #121820;
      color: #a09b8c;
      cursor: pointer;
      font-size: 12px;
      line-height: 16px;
    }
    .skin-card-back-close:hover {
      border-color: #c8aa6e;
      color: #f0e6d2;
    }
    .skin-card-back-options {
      display: flex;
      flex: 1 1 auto;
      flex-direction: column;
      gap: 6px;
      min-height: 0;
      margin-top: 6px;
      overflow-y: auto;
      padding-right: 2px;
    }
    .skin-option {
      display: flex;
      align-items: center;
      gap: 7px;
      flex: 0 0 auto;
      min-height: 55px;
      padding: 4px;
      border: 1px solid #4a4a48;
      border-radius: 3px;
      background: #151b21;
      color: #a09b8c;
      cursor: pointer;
      text-align: left;
      transition: border-color 0.2s, background 0.2s;
    }
    .skin-option:hover {
      border-color: #c8aa6e;
      background: #252b2d;
    }
    .skin-option.selected {
      border-color: #c8aa6e;
      background: #463714;
      color: #f0e6d2;
    }
    .skin-option img {
      width: 38px;
      height: 52px;
      flex: 0 0 38px;
      object-fit: cover;
      background: #0a0a0d;
    }
    .skin-option-name {
      overflow: hidden;
      font-family: "Beaufort for LOL", serif;
      font-size: 10px;
      line-height: 1.2;
      text-overflow: ellipsis;
    }
    #skin-selection-actions {
      display: flex;
      align-items: center;
      gap: 12px;
      margin-top: 12px;
      padding-top: 12px;
      border-top: 1px solid #463714;
      flex: 0 0 auto;
    }
    #skin-selection-count {
      flex: 1;
      color: #a09b8c;
      font-family: "Beaufort for LOL", serif;
      font-size: 13px;
    }
    #skin-selection-confirm {
      padding: 9px 18px;
      border: 1px solid #c8aa6e;
      border-radius: 3px;
      background: #1e2328;
      color: #c8aa6e;
      cursor: pointer;
      font-family: "Beaufort for LOL", serif;
      font-weight: bold;
    }
    #skin-selection-confirm:hover:not(:disabled) {
      background: #463714;
      color: #f0e6d2;
    }
    #skin-selection-confirm:disabled {
      opacity: 0.45;
      cursor: default;
    }

    /* The maps offered when a map mod is added, as the client shows its game
       modes: each one's emblem, lit on hover, and its name. One is picked */
    .rose-map-grid {
      display: flex;
      flex-wrap: wrap;
      justify-content: center;
      gap: 14px;
      padding: 10px 0 6px;
    }
    .rose-map-card {
      display: flex;
      flex-direction: column;
      align-items: center;
      width: 150px;
      padding: 12px 8px 10px;
      border: 1px solid transparent;
      border-radius: 4px;
      background: transparent;
      cursor: pointer;
      transition: border-color 0.2s, background 0.2s;
    }
    .rose-map-card:hover,
    .rose-map-card:focus-visible {
      border-color: #c8aa6e;
      background: rgba(200, 170, 110, 0.08);
      outline: none;
    }
    .rose-map-emblem {
      position: relative;
      width: 110px;
      height: 110px;
    }
    .rose-map-emblem img {
      position: absolute;
      inset: 0;
      width: 100%;
      height: 100%;
      object-fit: contain;
      transition: opacity 0.2s;
    }
    .rose-map-emblem img.is-hover,
    .rose-map-card:hover .rose-map-emblem img.is-default.has-hover,
    .rose-map-card:focus-visible .rose-map-emblem img.is-default.has-hover {
      opacity: 0;
    }
    .rose-map-card:hover .rose-map-emblem img.is-hover,
    .rose-map-card:focus-visible .rose-map-emblem img.is-hover {
      opacity: 1;
    }
    .rose-map-name {
      margin-top: 8px;
      font-family: "Beaufort for LOL", serif;
      font-size: 13px;
      letter-spacing: 0.05em;
      line-height: 1.25;
      color: #a09b8c;
      text-align: center;
    }
    .rose-map-card:hover .rose-map-name,
    .rose-map-card:focus-visible .rose-map-name {
      color: #f0e6d2;
    }

    /* Patch notes: the release notes of this version, as GitHub publishes them */
    .rose-notes-head {
      color: #f0e6d2;
      font-size: 15px;
      font-weight: 700;
      letter-spacing: 0.03em;
    }
    .rose-notes-date {
      margin-top: 2px;
      color: #a09b8c;
      font-size: 12px;
    }
    .rose-notes-body {
      margin-top: 12px;
      padding-right: 6px;
      color: #cdbe91;
      font-family: "LoL Body", "Spiegel", Arial, sans-serif;
      font-size: 13px;
      line-height: 1.5;
      overflow-wrap: anywhere;
    }
    .rose-notes-heading {
      margin: 12px 0 4px;
      color: #c8aa6e;
      font-family: "Beaufort for LOL", serif;
      font-size: 13px;
      font-weight: 700;
      letter-spacing: 0.05em;
      text-transform: uppercase;
    }
    .rose-notes-heading:first-child {
      margin-top: 0;
    }
    .rose-notes-bullet {
      position: relative;
      padding-left: 14px;
    }
    .rose-notes-bullet::before {
      content: "\\2022";
      position: absolute;
      left: 2px;
      color: #785a28;
    }
    .rose-notes-gap {
      height: 8px;
    }

    /* Shown while Rose imports a picked mod, and while it refreshes mods */
    #rose-mod-import-loading,
    #rose-mods-refresh-loading {
      position: fixed;
      top: 0;
      left: 0;
      width: 100%;
      height: 100%;
      z-index: 10003;
      background: rgba(0, 0, 0, 0.5);
      display: flex;
      align-items: center;
      justify-content: center;
    }
    .rose-mod-import-card {
      display: flex;
      flex-direction: column;
      align-items: center;
      gap: 14px;
      min-width: 280px;
      max-width: 420px;
      padding: 24px 28px;
      box-sizing: border-box;
      background: #010a13;
      border: 1px solid #c8aa6e;
      box-shadow: 0 4px 12px rgba(0, 0, 0, 0.5);
      font-family: "Beaufort for LOL", serif;
      text-align: center;
    }
    .rose-mod-import-spinner {
      width: 36px;
      height: 36px;
      box-sizing: border-box;
      border: 3px solid rgba(200, 170, 110, 0.25);
      border-top-color: #c8aa6e;
      border-radius: 50%;
      animation: roseModImportSpin 0.8s linear infinite;
    }
    @keyframes roseModImportSpin {
      to { transform: rotate(360deg); }
    }
    /* Once added: a green check draws itself, then the whole overlay fades out.
       It keeps the clicks until it is gone (one on it closes it): the client
       behind is not clickable through a window still on screen */
    #rose-mod-import-loading.is-done,
    #rose-mods-refresh-loading.is-done {
      animation: roseModImportFadeOut 0.25s ease 1.25s forwards;
    }
    /* A failed import, or a mod added with parts missing, does not fade: it
       stays until the user closes it (the second says it was understood) */
    #rose-mod-import-loading.is-done.has-errors,
    #rose-mod-import-loading.is-done.has-warning,
    #rose-mods-refresh-loading.is-done.has-errors {
      animation: none;
    }
    /* Another note to read: it fades the same way, later (MOD_IMPORT_NOTES_MS) */
    #rose-mod-import-loading.is-done.has-notes:not(.has-errors):not(.has-warning),
    #rose-mods-refresh-loading.is-done.has-notes:not(.has-errors) {
      animation: roseModImportFadeOut 0.4s ease 4.6s forwards;
    }
    /* The refresh of several mods: how far it is, and a way out */
    .rose-mods-refresh-count {
      color: #a09b8c;
      font-size: 12px;
    }
    .rose-mods-refresh-bar {
      width: 100%;
      height: 4px;
      background: rgba(200, 170, 110, 0.2);
    }
    .rose-mods-refresh-bar > div {
      width: 0;
      height: 100%;
      background: #c8aa6e;
      transition: width 0.3s ease;
    }
    .rose-mod-import-close:disabled,
    .rose-mod-import-close:disabled:hover {
      opacity: 0.5;
      cursor: default;
      border-color: #463714;
      color: #cdbe91;
    }
    .rose-mod-import-close {
      padding: 4px 16px;
      border: 1px solid #463714;
      background: #1e2328;
      color: #cdbe91;
      cursor: pointer;
      font-family: "Beaufort for LOL", serif;
      font-size: 12px;
    }
    .rose-mod-import-close:hover {
      border-color: #c8aa6e;
      color: #f0e6d2;
    }
    @keyframes roseModImportFadeOut {
      to { opacity: 0; }
    }
    .rose-mod-import-check {
      display: block;
      width: 36px;
      height: 36px;
      fill: none;
      stroke: #2ec27e;
      stroke-width: 4;
      stroke-linecap: round;
      stroke-linejoin: round;
      animation: roseModImportPop 0.3s ease-out 0.5s;
    }
    .rose-mod-import-check circle {
      stroke-dasharray: 151;
      stroke-dashoffset: 151;
      transform: rotate(-90deg);
      transform-origin: 26px 26px;
      animation: roseModImportDraw 0.4s ease-out forwards;
    }
    .rose-mod-import-check path {
      stroke-dasharray: 32;
      stroke-dashoffset: 32;
      animation: roseModImportDraw 0.25s ease-out 0.35s forwards;
    }
    .rose-mod-import-error {
      display: block;
      color: #ff6b6b;
      font-size: 30px;
      font-weight: bold;
    }
    /* A mod added with parts that cannot be applied: the check's circle,
       drawn the same way, with an exclamation mark, in amber */
    .rose-mod-import-check.is-warning {
      stroke: #f0b232;
    }
    @keyframes roseModImportDraw {
      to { stroke-dashoffset: 0; }
    }
    @keyframes roseModImportPop {
      50% { transform: scale(1.12); }
    }
    .rose-mod-import-title {
      color: #f0e6d2;
      font-size: 14px;
      font-weight: bold;
    }
    .rose-mod-import-file {
      max-width: 100%;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
      color: #a09b8c;
      font-size: 12px;
    }
    .rose-mod-import-messages {
      display: flex;
      flex-direction: column;
      gap: 6px;
      max-height: 180px;
      overflow: auto;
      font-size: 13px;
      line-height: 1.45;
      text-align: left;
      overflow-wrap: anywhere;
    }
    .rose-mod-import-messages.is-single {
      text-align: center;
    }
    .rose-mod-import-messages .is-error {
      color: #ff9a9a;
    }
    .rose-mod-import-messages .is-note {
      color: #f0e6d2;
    }
    .rose-mod-import-messages .is-warning {
      color: #a09b8c;
    }
  `;
  }

  // For code that runs on every mutation or poll: report each failure once
  const warnedFailures = new Set();
  function warnOnce(message, error) {
    if (warnedFailures.has(message)) return;
    warnedFailures.add(message);
    log("warn", message, String(error));
  }

  function log(level, message, data = null) {
    const consoleMethod =
      level === "error"
        ? console.error
        : level === "warn"
          ? console.warn
          : console.log;
    consoleMethod(`${LOG_PREFIX} ${message}`, data || "");
  }

  function handleSettingsData(payload) {
    currentSettings = {
      threshold: Math.max(THRESHOLD_MIN_S, Math.min(THRESHOLD_MAX_S, payload.threshold || THRESHOLD_DEFAULT_S)),
      autostart: payload.autostart || false,
      hideEmptyCategories: payload.hideEmptyCategories || false,
      gamePath: payload.gamePath || "",
      gamePathValid: payload.gamePathValid || false,
      version: payload.version || "",
    };
    // Update version badge if the panel is already open
    const badge = document.getElementById("rose-version-badge");
    if (badge && payload.version) {
      badge.textContent = `v${payload.version}`;
    }
    updateSettingsForm();
    // Badge count should reflect what's actually in diagnostics (and not change while dragging sliders).
    const localCount = currentSessionErrors().length;
    if (localCount > 0) {
      updateErrorBadges(true, localCount);
    } else {
      updateErrorBadges(!!payload.hasErrors, payload.errorsCount || 0);
    }
    // If backend reports errors but we don't have the list yet, fetch it once so we can
    // show per-category guidance and clear it after Save (not while dragging).
    if (payload.hasErrors && localCount === 0) {
      requestDiagnostics();
    }
    log("info", "Settings data received", currentSettings);
  }

  let diagnosticsDialog = null;
  let diagnosticsState = { errors: [], path: "", settingsSnapshot: null, baseSkinStats: null, sessionStart: null };
  let errorBadgeState = { hasErrors: false, count: 0 };
  // The mods to refresh (see "Mods to refresh" below): the Rose icon's count reads it too
  let modsRefreshState = { mods: [], running: false, allowed: true };
  let modsRefreshProgress = "";
  let modsRefreshing = new Set();  // the ids asked for, until Rose answers
  let modsRefreshOverlayHidden = false;  // put away for this run (a match was found)
  let _badgeObserverStarted = false;
  let _pendingSave = null;
  let _diagnosticsPollId = null;
  let _flyoutRepositionTimer = null;

  function _clamp(n, min, max) {
    return Math.max(min, Math.min(max, n));
  }

  // Errors from this run of Rose: an earlier session's don't light up Troubleshooting
  function currentSessionErrors() {
    const errors = Array.isArray(diagnosticsState.errors) ? diagnosticsState.errors : [];
    return errors.filter((e) => e?.thisSession !== false);
  }

  function _diagnosticsCategory(e) {
    const raw = String(e?.text || e?.msg || "").trim();
    const code = String(e?.code || "").trim();

    if (code === "BASE_SKIN_FORCE_SLOW" || code === "BASE_SKIN_VERIFY_FAILED") return "injection_threshold";

    if (/Injection\s*Threshold/i.test(raw)) return "injection_threshold";

    return "other";
  }

  function _getRecommendedForCategory(category, errors) {
    const snap = diagnosticsState?.settingsSnapshot || null;
    const snapThreshold =
      typeof snap?.threshold === "number" && Number.isFinite(snap.threshold) ? snap.threshold : null;

    if (category === "injection_threshold") {
      // Prefer explicit recommendation if present.
      const recs = (errors || [])
        .map((e) => e?.recommendedThresholdS)
        .filter((v) => typeof v === "number" && Number.isFinite(v));
      if (recs.length) return _clamp(Math.max(...recs), THRESHOLD_MIN_S, THRESHOLD_MAX_S);
      // Otherwise: stable heuristic based on the settings at the time diagnostics were fetched.
      if (typeof snapThreshold === "number") return _clamp(snapThreshold + 0.25, THRESHOLD_MIN_S, THRESHOLD_MAX_S);
      return null;
    }

    return null;
  }

  function getEffectiveDiagnosticsErrors() {
    const errors = Array.isArray(diagnosticsState.errors) ? diagnosticsState.errors : [];
    if (errors.length === 0) return [];

    // Group by category so we can drop the whole category once resolved.
    const byCat = new Map();
    for (const e of errors) {
      const cat = _diagnosticsCategory(e);
      if (!byCat.has(cat)) byCat.set(cat, []);
      byCat.get(cat).push(e);
    }

    const curThreshold = typeof currentSettings?.threshold === "number" ? currentSettings.threshold : null;

    const resolved = new Set();
    for (const [cat, list] of byCat.entries()) {
      const rec = _getRecommendedForCategory(cat, list);
      if (rec == null) continue;

      if (cat === "injection_threshold" && typeof curThreshold === "number" && curThreshold >= (rec - 1e-6)) {
        resolved.add(cat);
      }
    }

    if (resolved.size === 0) return errors;
    return errors.filter((e) => !resolved.has(_diagnosticsCategory(e)));
  }

  function getResolvedDiagnosticsCategories() {
    const all = Array.isArray(diagnosticsState?.errors) ? diagnosticsState.errors : [];
    if (all.length === 0) return [];
    const allCats = new Set(all.map(_diagnosticsCategory));
    const remainingCats = new Set(getEffectiveDiagnosticsErrors().map(_diagnosticsCategory));

    const resolved = [];
    for (const cat of allCats) {
      if (cat === "other") continue;
      if (!remainingCats.has(cat)) resolved.push(cat);
    }
    return resolved;
  }

  function handleDiagnosticsData(payload) {
    // Snapshot the settings at the time we fetched diagnostics so "recommended" targets stay stable
    // while the user is dragging sliders.
    const snapshot =
      currentSettings && typeof currentSettings === "object"
        ? {
            threshold: currentSettings.threshold,
          }
        : null;
    diagnosticsState = {
      errors: Array.isArray(payload.errors) ? payload.errors : [],
      path: payload.path || "",
      settingsSnapshot: snapshot,
      baseSkinStats: payload.baseSkinStats || null,
      sessionStart: typeof payload.sessionStart === "number" ? payload.sessionStart : null,
    };
    const current = currentSessionErrors();
    updateErrorBadges(current.length > 0, current.length);
    renderDiagnosticsDialog();
    renderThresholdBenchmark();
  }

  function getResolvedCategoriesForSavedValues(values) {
    // Only consider a category "fixed" if:
    // - the saved value meets/exceeds the recommended target, AND
    // - the user actually increased it compared to the snapshot from when diagnostics were fetched.
    const eps = 1e-6;
    const all = Array.isArray(diagnosticsState?.errors) ? diagnosticsState.errors : [];
    if (!all.length || !values) return [];

    const snap = diagnosticsState?.settingsSnapshot || null;
    const snapThreshold = typeof snap?.threshold === "number" ? snap.threshold : null;

    const byCat = new Map();
    for (const e of all) {
      const cat = _diagnosticsCategory(e);
      if (!byCat.has(cat)) byCat.set(cat, []);
      byCat.get(cat).push(e);
    }

    const resolved = [];
    for (const [cat, list] of byCat.entries()) {
      if (cat === "other") continue;
      const rec = _getRecommendedForCategory(cat, list);
      if (rec == null) continue;

      if (cat === "injection_threshold") {
        const saved = typeof values.threshold === "number" ? values.threshold : null;
        const increased = typeof snapThreshold === "number" ? saved != null && saved > (snapThreshold + eps) : true;
        if (saved != null && saved >= (rec - eps) && increased) resolved.push(cat);
      }
    }

    return resolved;
  }

  function updateErrorBadges(hasErrors, count) {
    errorBadgeState = { hasErrors: !!hasErrors, count: Number(count) || 0 };
    applyErrorBadges();
  }

  // Reconnect screen: let the player stop Rose's injection when a mod crashes the game
  let _reconnectObserverStarted = false;
  // The client detaches the reconnect screen while hidden, so querySelector can't reach it
  const _stopInjectionButtons = new Set();
  function addStopInjectionButton() {
    const container = document.querySelector(".reconnect-button-container");
    if (!container || container.querySelector(".rose-stop-injection")) return;

    const button = document.createElement("lol-uikit-flat-button");
    button.className = "rose-stop-injection";
    button.setAttribute("margin-right", "10px");
    resetStopInjectionButton(button);
    _stopInjectionButtons.add(button);
    button.addEventListener("click", () => {
      if (!bridge || button.hasAttribute("disabled")) return;
      bridge.send({ type: "stop-injection" });
      button.setAttribute("disabled", "true");
      labelStopInjectionButton(button);
    });
    container.appendChild(button);
  }

  function labelStopInjectionButton(button) {
    button.title = t("Stop Rose's injection, then reconnect without mods (use this if a mod crashes your game)");
    button.textContent = button.hasAttribute("disabled") ? t("Mods disabled") : t("Disable Rose mods");
  }

  function resetStopInjectionButton(button) {
    button.removeAttribute("disabled");
    labelStopInjectionButton(button);
  }

  // Menus on screen follow a language change
  window.addEventListener("rose-i18n-changed", () => {
    _stopInjectionButtons.forEach(labelStopInjectionButton);
    const navItem = document.querySelector("lol-uikit-navigation-item.menu_item_Golden.Rose");
    if (settingsPanel && document.getElementById(PANEL_ID) && navItem) {
      createSettingsFlyout(navItem);
    }
    if (diagnosticsDialog) {
      // Closes the open one, then opens it again
      openDiagnosticsDialog();
      openDiagnosticsDialog();
    }
  });

  // The client reuses the reconnect screen, so re-enable the button for each new game
  function handleReconnectPhaseChange(payload) {
    // Keep it disabled only while the same game is running or reconnecting
    if (["InProgress", "Reconnect", "GameStart"].includes(payload?.phase)) return;
    _stopInjectionButtons.forEach(resetStopInjectionButton);
  }

  function startReconnectObserver() {
    if (_reconnectObserverStarted) return;
    _reconnectObserverStarted = true;
    addStopInjectionButton();
    new MutationObserver(addStopInjectionButton).observe(document.body, { childList: true, subtree: true });
  }

  function startBadgeObserver() {
    if (_badgeObserverStarted) return;
    _badgeObserverStarted = true;

    // Re-apply badges when the Golden Rose nav item is injected by ROSE-UI (or recreated by Ember).
    const tryApply = () => {
      try {
        applyErrorBadges();
      } catch (e) {
        warnOnce("Could not show the error badges", e);
      }
    };

    try {
      const obs = new MutationObserver(() => {
        // Only bother if we actually have errors to show (keeps it cheap)
        if (!errorBadgeState.hasErrors) return;
        tryApply();
      });
      obs.observe(document.body, { childList: true, subtree: true });

      // Also retry a few times after startup (covers cases where body observer misses early churn)
      let attempts = 0;
      const id = setInterval(() => {
        attempts += 1;
        tryApply();
        if (attempts >= 20) clearInterval(id); // ~10s max
      }, 500);
    } catch (e) {
      // Fallback: periodic best-effort if MutationObserver fails
      let attempts = 0;
      const id = setInterval(() => {
        attempts += 1;
        tryApply();
        if (attempts >= 20) clearInterval(id);
      }, 500);
    }
  }

  function applyErrorBadges() {
    // Sidebar "Golden Rose" nav icon badge
    const navItem = document.querySelector(
      "lol-uikit-navigation-item.menu_item_Golden.Rose"
    );
    if (navItem) {
      const host =
        navItem.querySelector(".menu-item-icon-wrapper") ||
        navItem.querySelector(".menu-item-icon") ||
        navItem;

      host.style.position = host.style.position || "relative";
      // Use warning image overlay (assets/red-warning.png) on the top-right of the Rose icon.
      let badge = host.querySelector("#rose-errors-badge");
      if (errorBadgeState.hasErrors) {
        if (!badge) {
          badge = document.createElement("div");
          badge.id = "rose-errors-badge";
          badge.classList.add("rose-warning-glow");
          // Position + size for the warning overlay
          badge.style.position = "absolute";
          badge.style.top = "-10px";
          badge.style.right = "-10px";
          badge.style.width = "14px";
          badge.style.height = "14px";
          badge.style.backgroundImage = `url(http://127.0.0.1:${window.__roseBridge ? window.__roseBridge.port : 50000}/asset/red-warning.png)`;
          badge.style.backgroundSize = "contain";
          badge.style.backgroundRepeat = "no-repeat";
          badge.style.backgroundPosition = "center";
          badge.style.pointerEvents = "none";
          host.appendChild(badge);
        }
        // Keep text empty; this overlay is purely visual.
      } else if (badge) {
        badge.remove();
      }

      // Mods to refresh: an amber dot on the icon's lower corner, no count
      // (Manage custom mods says how many; the red warning above is for errors)
      const stale = (modsRefreshState.mods || []).length;
      let refreshBadge = host.querySelector("#rose-refresh-badge");
      if (stale > 0) {
        if (!refreshBadge) {
          refreshBadge = document.createElement("div");
          refreshBadge.id = "rose-refresh-badge";
          refreshBadge.style.cssText = "position:absolute;bottom:-5px;right:-7px;width:10px;height:10px;"
            + "border-radius:50%;background:#f0b232;"
            + "box-shadow:0 0 0 2px #010a13,0 0 8px 1px rgba(240,178,50,0.8);"
            + "pointer-events:none;z-index:2;";
          host.appendChild(refreshBadge);
        }
      } else if (refreshBadge) {
        refreshBadge.remove();
      }
    }

    // Troubleshooting button: glows red, with the error count after its label
    const tb = document.getElementById("troubleshoot-button");
    if (tb) {
      let count = tb.querySelector("#rose-troubleshoot-count");
      tb.classList.toggle("rose-troubleshoot-alert", errorBadgeState.hasErrors);
      if (errorBadgeState.hasErrors) {
        if (!count) {
          count = document.createElement("span");
          count.id = "rose-troubleshoot-count";
          count.style.marginLeft = "6px";
          count.style.color = "#e8615a";
          count.style.pointerEvents = "none";
          tb.appendChild(count);
        }
        count.textContent = errorBadgeState.count > 0 ? `(${errorBadgeState.count})` : "";
      } else if (count) {
        count.remove();
      }
    }
  }

  function handlePathValidationResult(payload) {
    const pathInput = document.getElementById("game-path-input");
    const pathStatus = document.getElementById("path-status");

    if (!pathInput || !pathStatus) {
      return;
    }

    // Only update if this validation is for the current path value
    const currentPath = pathInput.value.trim();
    if (payload.gamePath === currentPath) {
      const isValid = payload.valid === true;
      pathStatus.textContent = isValid ? "✅" : "❌";

      // Update current settings if this is the saved path
      if (currentPath === currentSettings.gamePath) {
        currentSettings.gamePathValid = isValid;
      }
    }
  }

  function handleSettingsSaved(payload) {
    if (payload.success) {
      log("info", "Settings saved successfully", payload);
      // Show success message to user
      const saveButton = document.getElementById("save-button");
      if (saveButton) {
        const originalText = saveButton.textContent;
        saveButton.textContent = t("Saved!");
        setTimeout(() => {
          saveButton.textContent = originalText;
        }, 2000);
      }

      // After a successful save: if the user actually increased a value enough to satisfy the
      // recommendation, clear all diagnostics entries from that category so they stay gone.
      try {
        if (_pendingSave) {
          const cats = getResolvedCategoriesForSavedValues(_pendingSave);
          if (cats.length > 0) {
            if (bridge) bridge.send({ type: "diagnostics-clear-category", categories: cats });
          }
        }
      } catch (e) {
        log("warn", "Could not clear the saved categories from Troubleshooting", String(e));
      }
      _pendingSave = null;

      // Refresh settings + diagnostics + badges after save
      requestSettings();
      requestDiagnostics();
    } else {
      log("error", "Settings save failed", payload);
      // Show error message to user
      const saveButton = document.getElementById("save-button");
      if (saveButton) {
        const originalText = saveButton.textContent;
        saveButton.textContent = payload.error ? tAny(payload.error) : t("Error saving settings");
        saveButton.style.background = "#8b0000";
        setTimeout(() => {
          saveButton.textContent = originalText;
          saveButton.style.background = "";
        }, 3000);
      }
    }
  }

  function validateGamePath(path) {
    if (!path || !path.trim()) {
      return false;
    }
    // Basic validation - check if path contains "League of Legends"
    // Full validation is done on Python side
    return path.trim().length > 0;
  }

  // Language of Rose's menus: a code badge in the corner of Settings, applied as soon as it is picked
  function createLanguagePicker() {
    const i18n = window.RoseI18n;
    const setting = i18n.setting || "auto";
    const languages = i18n.languages || {};

    const picker = document.createElement("div");
    picker.className = "rose-language-picker";

    const badge = document.createElement("button");
    badge.type = "button";
    badge.className = "rose-language-badge";
    badge.textContent = languageBadge(i18n.language);
    badge.title = `${t("Language:")} ${setting === "auto" ? t("Auto (client language)") : languages[setting] || setting}`;
    picker.appendChild(badge);

    const menu = document.createElement("div");
    menu.className = "rose-language-menu";
    [["auto", t("Auto (client language)")], ...Object.entries(languages)].forEach(([value, name]) => {
      const item = document.createElement("div");
      item.className = "rose-language-item";
      if (value === setting) item.classList.add("selected");
      const code = document.createElement("span");
      code.className = "rose-language-code";
      code.textContent = value === "auto" ? "AUTO" : languageBadge(value);
      const label = document.createElement("span");
      label.textContent = name;
      item.append(code, label);
      item.addEventListener("click", (e) => {
        e.stopPropagation();
        close();
        if (value !== setting && bridge) bridge.send({ type: "language-save", language: value });
      });
      menu.appendChild(item);
    });

    const onOutside = (e) => {
      if (!picker.contains(e.target) && !menu.contains(e.target)) close();
    };
    const onKey = (e) => {
      if (e.key === "Escape") close();
    };
    // The list opens in <body>, above the whole panel: League's dropdowns
    // further down the panel would cover it otherwise
    function open() {
      const rect = badge.getBoundingClientRect();
      menu.style.top = `${Math.round(rect.bottom + 6)}px`;
      menu.style.right = `${Math.round(window.innerWidth - rect.right)}px`;
      document.body.appendChild(menu);
      picker.classList.add("open");
      document.addEventListener("mousedown", onOutside, true);
      document.addEventListener("keydown", onKey, true);
      window.addEventListener("resize", close);
      const selected = menu.querySelector(".selected");
      if (selected) menu.scrollTop = selected.offsetTop - (menu.clientHeight - selected.offsetHeight) / 2;
    }
    function close() {
      picker.classList.remove("open");
      menu.remove();
      document.removeEventListener("mousedown", onOutside, true);
      document.removeEventListener("keydown", onKey, true);
      window.removeEventListener("resize", close);
    }
    badge.addEventListener("click", (e) => {
      e.stopPropagation();
      if (picker.classList.contains("open")) close();
      else open();
    });
    return picker;
  }

  // The language list lives in <body>: it goes with the panel it was opened from
  function closeLanguageMenu() {
    document.querySelectorAll(".rose-language-menu").forEach((menu) => menu.remove());
  }

  // The (i) icon whose tooltip is shown. One listener pair for every panel
  // opened: the flyout is rebuilt on each open and its icons go with it.
  let _tooltipOwner = null;
  function repositionSettingsTooltip() {
    if (!_tooltipOwner) return;
    const tt = document.getElementById("rose-global-tooltip");
    if (!tt || tt.getAttribute("data-show") !== "true") return;
    if (!_tooltipOwner.btn.isConnected) {
      _tooltipOwner = null;
      return;
    }
    _tooltipOwner.reposition();
  }
  // Keep tooltip in correct position while resizing/scrolling
  window.addEventListener("resize", repositionSettingsTooltip);
  window.addEventListener("scroll", repositionSettingsTooltip, true);

  function createSettingsFlyout(navItem) {
    closeLanguageMenu();
    // Remove existing panel if any
    const existingPanel = document.getElementById(PANEL_ID);
    if (existingPanel) {
      existingPanel.remove();
    }

    // Create panel container (fixed positioning for viewport-relative coordinates)
    const panel = document.createElement("div");
    panel.id = PANEL_ID;
    panel.style.position = "fixed";
    panel.style.top = "0";
    panel.style.left = "0";
    panel.style.width = "100%";
    panel.style.height = "100%";
    panel.style.zIndex = "10000";
    panel.style.pointerEvents = "none";
    document.body.appendChild(panel);

    // Create backdrop for click-outside-to-close
    const backdrop = document.createElement("div");
    backdrop.style.position = "fixed";
    backdrop.style.top = "0";
    backdrop.style.left = "0";
    backdrop.style.width = "100%";
    backdrop.style.height = "100%";
    backdrop.style.zIndex = "9999";
    backdrop.style.background = "transparent";
    backdrop.style.pointerEvents = "all";
    backdrop.addEventListener("click", (e) => {
      // Only close if clicking directly on backdrop, not on flyout
      if (e.target === backdrop) {
        closeSettingsPanel();
      }
    });
    panel.appendChild(backdrop);

    // Get the actual icon element position (not the parent container)
    const iconElement =
      navItem.querySelector(".menu-item-icon") ||
      navItem.querySelector(".menu-item-icon-wrapper") ||
      navItem;
    const iconRect = iconElement.getBoundingClientRect();

    // Create flyout frame
    let flyoutFrame;
    try {
      flyoutFrame = document.createElement("lol-uikit-flyout-frame");
      flyoutFrame.id = FLYOUT_ID;
      flyoutFrame.className = "flyout";
      flyoutFrame.setAttribute("orientation", "bottom");
      flyoutFrame.setAttribute("animated", "true");
      flyoutFrame.setAttribute("show", "true");
    } catch (e) {
      log("debug", "Could not create custom element, using div", e);
      flyoutFrame = document.createElement("div");
      flyoutFrame.id = FLYOUT_ID;
      flyoutFrame.className = "flyout";
    }

    // Use absolute positioning within the fixed panel container
    flyoutFrame.style.position = "absolute";
    flyoutFrame.style.overflow = "visible";
    // Position below the icon, centered horizontally on the icon
    flyoutFrame.style.top = `${iconRect.bottom + 45}px`;
    flyoutFrame.style.left = `${iconRect.left + iconRect.width / 2}px`;
    flyoutFrame.style.transform = "translateX(-50%)"; // Center the panel on the icon
    flyoutFrame.style.zIndex = "10001";
    flyoutFrame.style.pointerEvents = "all";
    flyoutFrame.style.setProperty("background", "transparent", "important");
    flyoutFrame.style.setProperty(
      "background-color",
      "transparent",
      "important"
    );
    flyoutFrame.style.setProperty("background-image", "none", "important");
    flyoutFrame.style.setProperty("border", "none", "important");
    flyoutFrame.style.setProperty("box-shadow", "none", "important");
    flyoutFrame.style.setProperty("margin", "0", "important");
    flyoutFrame.style.setProperty("padding", "0", "important");
    flyoutFrame.style.setProperty("overflow", "visible", "important");

    // Force remove any default classes that might add background
    if (flyoutFrame.classList) {
      flyoutFrame.classList.forEach((cls) => {
        if (cls.includes("background") || cls.includes("bg-")) {
          flyoutFrame.classList.remove(cls);
        }
      });
    }

    // Prevent click from closing
    flyoutFrame.addEventListener("click", (e) => {
      e.stopPropagation();
    });

    // Create flyout content
    let flyoutContent;
    try {
      flyoutContent = document.createElement("lc-flyout-content");
    } catch (e) {
      log("debug", "Could not create lc-flyout-content, using div", e);
      flyoutContent = document.createElement("div");
      flyoutContent.className = "lc-flyout-content";
    }

    // Create settings form
    const form = document.createElement("div");
    form.style.width = "100%";
    form.style.display = "flex";
    form.style.flexDirection = "column";
    form.style.alignItems = "center";

    function getOrCreateGlobalTooltip() {
      let el = document.getElementById("rose-global-tooltip");
      if (el) return el;

      el = document.createElement("div");
      el.id = "rose-global-tooltip";
      el.setAttribute("role", "tooltip");
      el.setAttribute("data-show", "false");
      document.body.appendChild(el);
      return el;
    }

    function hideGlobalTooltip() {
      _tooltipOwner = null;
      const el = document.getElementById("rose-global-tooltip");
      if (!el) return;
      el.setAttribute("data-show", "false");
    }

    function showGlobalTooltipFor(anchorEl, text) {
      const tooltip = getOrCreateGlobalTooltip();
      tooltip.textContent = text;
      tooltip.setAttribute("data-show", "true");

      // Measure after setting text
      const margin = 10;
      const rect = anchorEl.getBoundingClientRect();
      const tRect = tooltip.getBoundingClientRect();

      // Prefer above, fallback below if not enough room
      const preferredTop = rect.top - tRect.height - margin;
      const belowTop = rect.bottom + margin;
      const useTop = preferredTop >= 8;
      const top = useTop ? preferredTop : belowTop;
      tooltip.setAttribute("data-placement", useTop ? "top" : "bottom");

      // Center horizontally on icon, clamp to viewport
      let left = rect.left + rect.width / 2 - tRect.width / 2;
      const maxLeft = window.innerWidth - tRect.width - 8;
      left = Math.max(8, Math.min(maxLeft, left));

      tooltip.style.left = `${Math.round(left)}px`;
      tooltip.style.top = `${Math.round(top)}px`;

      // Nudge the arrow towards the anchor if clamped
      const anchorCenterX = rect.left + rect.width / 2;
      const arrowX = Math.max(12, Math.min(tRect.width - 12, anchorCenterX - left));
      tooltip.style.setProperty("--rose-tooltip-arrow-x", `${Math.round(arrowX)}px`);
    }

    function createTooltipButton(tooltipText, ariaLabel) {
      const wrapper = document.createElement("span");
      wrapper.className = "rose-tooltip-wrapper";

      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "rose-tooltip-icon";
      btn.setAttribute("aria-label", ariaLabel || t("Info"));

      // prevent accidental focus/drag interactions with nearby controls
      btn.addEventListener("click", (e) => {
        e.preventDefault();
        e.stopPropagation();
      });

      const reposition = () => showGlobalTooltipFor(btn, tooltipText);
      const show = () => {
        _tooltipOwner = { btn, reposition };
        reposition();
      };
      const hide = () => hideGlobalTooltip();

      btn.addEventListener("mouseenter", show);
      btn.addEventListener("mouseleave", hide);
      btn.addEventListener("focus", show);
      btn.addEventListener("blur", hide);

      wrapper.appendChild(btn);
      return wrapper;
    }

    // Title + version badge inline
    const titleRow = document.createElement("div");
    titleRow.style.cssText = "display:flex;align-items:baseline;justify-content:center;gap:8px;margin-bottom:4px";

    const title = document.createElement("div");
    title.className = "settings-title";
    title.textContent = t("Settings");
    title.style.marginBottom = "0";
    titleRow.appendChild(title);

    const versionBadge = document.createElement("span");
    versionBadge.id = "rose-version-badge";
    versionBadge.style.cssText = [
      "font-size: 11px",
      "color: #a09b8c",
      "font-family: Beaufort for LOL, serif",
      "letter-spacing: 0.06em",
    ].join(";");
    versionBadge.textContent = currentSettings.version ? `v${currentSettings.version}` : "";
    titleRow.appendChild(versionBadge);

    if (window.RoseI18n) {
      // The title alone is centered on the panel: the version hangs to its right
      // and the language picker sits in the corner
      titleRow.style.position = "relative";
      titleRow.style.alignSelf = "stretch";
      title.style.width = "auto";
      title.style.position = "relative";
      versionBadge.style.position = "absolute";
      versionBadge.style.left = "100%";
      versionBadge.style.bottom = "3px";
      versionBadge.style.marginLeft = "8px";
      versionBadge.style.fontWeight = "normal";
      versionBadge.style.whiteSpace = "nowrap";
      title.appendChild(versionBadge);
      titleRow.appendChild(createLanguagePicker());
    }

    form.appendChild(titleRow);

    // Injection threshold section
    const thresholdSection = document.createElement("div");
    thresholdSection.className = "settings-section";

    const thresholdLabel = document.createElement("label");
    thresholdLabel.className = "settings-label";
    const thresholdLabelText = document.createElement("span");
    thresholdLabelText.textContent = t("Injection Threshold (seconds):");
    thresholdLabel.appendChild(
      createTooltipButton(
        t("The injection threshold is how long before the end of champion select Rose takes your selection: the skin you are hovering and your custom mods. Rose then writes it into the game's files just before the game starts, and puts the original files back after the game.\n\nFor example, at 0.5 seconds, what is selected 0.5 seconds before champion select ends is what you get in game. From that moment the Custom mods button is greyed out: a later change would not be applied.\n\nRose prepares your selection in the background while you choose. Selecting or deselecting mods in the last moments of champion select can leave it too little time, and a mod may then be missing from that game. Make your choices a few seconds before the end.\n\nIf your PC or connection is on the slower side, you may need to raise this value (0.35 to 2 seconds)."),
        t("Injection threshold info")
      )
    );
    thresholdLabel.appendChild(thresholdLabelText);
    thresholdSection.appendChild(thresholdLabel);

    const thresholdValue = document.createElement("span");
    thresholdValue.className = "settings-value";
    thresholdValue.id = "threshold-value";
    // Built at the value Rose last sent, not the default: the knob would slide
    // from the default to it each time the panel opens
    const thresholdShown = _clamp(
      typeof currentSettings?.threshold === "number" ? currentSettings.threshold : THRESHOLD_DEFAULT_S,
      THRESHOLD_MIN_S, THRESHOLD_MAX_S);
    thresholdValue.textContent = `${thresholdShown.toFixed(2)} s`;
    thresholdLabel.appendChild(thresholdValue);

    // Create slider container with League of Legends style
    const thresholdSliderContainer = document.createElement("div");
    thresholdSliderContainer.className = "lol-settings-slider-component";
    thresholdSliderContainer.style.display = "flex";
    thresholdSliderContainer.style.alignItems = "center";
    thresholdSliderContainer.style.width = "100%";
    thresholdSliderContainer.style.marginTop = "10px";

    const thresholdSliderWrapper = document.createElement("div");
    thresholdSliderWrapper.className = "lol-settings-slider";
    thresholdSliderWrapper.style.width = "400px";
    thresholdSliderWrapper.style.height = "30px";
    thresholdSliderWrapper.style.position = "relative";

    const thresholdSlider = document.createElement("input");
    thresholdSlider.type = "range";
    thresholdSlider.id = "threshold-slider";
    // The slider counts hundredths of a second
    thresholdSlider.min = String(Math.round(THRESHOLD_MIN_S * 100));
    thresholdSlider.max = String(Math.round(THRESHOLD_MAX_S * 100));
    thresholdSlider.value = String(Math.round(thresholdShown * 100));
    thresholdSlider.style.width = "100%";
    thresholdSlider.style.height = "100%";
    thresholdSlider.style.opacity = "0";
    thresholdSlider.style.cursor = "pointer";
    thresholdSlider.style.position = "absolute";
    thresholdSlider.style.zIndex = "2";

    const thresholdSliderUI = document.createElement("div");
    thresholdSliderUI.className = "lol-uikit-slider-wrapper horizontal";
    thresholdSliderUI.style.position = "relative";
    thresholdSliderUI.style.height = "30px";
    thresholdSliderUI.style.width = "100%";

    const thresholdSliderBase = document.createElement("div");
    thresholdSliderBase.className = "lol-uikit-slider-base";
    thresholdSliderBase.style.height = "30px";
    thresholdSliderBase.style.width = "100%";
    thresholdSliderBase.style.position = "absolute";

    const thresholdTrack = document.createElement("div");
    thresholdTrack.className = "lol-uikit-slider-base-track";
    thresholdTrack.style.position = "absolute";
    thresholdTrack.style.top = "14px";
    thresholdTrack.style.left = "0";
    thresholdTrack.style.width = "calc(100% - 2.5px)";
    thresholdTrack.style.height = "2px";
    thresholdTrack.style.background = "#1e2328";

    // Calculate initial position for threshold slider
    const thresholdInitialValue = Math.round(thresholdShown * 100);
    const thresholdMin = Math.round(THRESHOLD_MIN_S * 100);
    const thresholdMax = Math.round(THRESHOLD_MAX_S * 100);
    const thresholdPercentage = ((thresholdInitialValue - thresholdMin) / (thresholdMax - thresholdMin)) * 100;
    const thresholdSliderWidth = 400;
    const thresholdButtonWidth = 30;
    const thresholdMaxPosition = thresholdSliderWidth - thresholdButtonWidth; // 370px max
    const thresholdInitialPosition = (thresholdPercentage / 100) * thresholdMaxPosition;

    const thresholdFill = document.createElement("div");
    thresholdFill.className = "lol-uikit-slider-fill";
    thresholdFill.style.width = `${thresholdInitialPosition}px`;
    thresholdFill.style.height = "2px";
    thresholdFill.style.background = "linear-gradient(to left, #695625, #463714)";
    thresholdFill.style.position = "absolute";
    thresholdFill.style.top = "13px";
    thresholdFill.style.border = "thin solid #010a13";
    thresholdFill.style.transition = "width 0.1s ease-out, background 0.2s ease";

    const thresholdButton = document.createElement("div");
    thresholdButton.className = "lol-uikit-slider-button";
    thresholdButton.style.left = `${thresholdInitialPosition}px`;
    thresholdButton.style.width = "30px";
    thresholdButton.style.height = "30px";
    thresholdButton.style.background = "url('/fe/lol-uikit/images/slider-btn.png') no-repeat top left";
    thresholdButton.style.backgroundSize = "100%";
    thresholdButton.style.position = "absolute";
    thresholdButton.style.top = "0px";
    thresholdButton.style.cursor = "pointer";
    thresholdButton.style.transition = "left 0.1s ease-out, background-position 0.2s ease";

    thresholdSliderBase.appendChild(thresholdTrack);
    thresholdSliderBase.appendChild(thresholdFill);
    thresholdSliderBase.appendChild(thresholdButton);
    thresholdSliderUI.appendChild(thresholdSliderBase);
    thresholdSliderWrapper.appendChild(thresholdSlider);
    thresholdSliderWrapper.appendChild(thresholdSliderUI);
    thresholdSliderContainer.appendChild(thresholdSliderWrapper);
    thresholdSection.appendChild(thresholdSliderContainer);

    // Benchmark info placeholder (populated when diagnostics data arrives)
    const benchmarkInfo = document.createElement("div");
    benchmarkInfo.id = "rose-threshold-benchmark";
    benchmarkInfo.style.marginTop = "6px";
    benchmarkInfo.style.fontSize = "11px";
    benchmarkInfo.style.fontFamily = "'Beaufort for LOL', serif";
    benchmarkInfo.style.color = "#7e6f4e";
    thresholdSection.appendChild(benchmarkInfo);

    form.appendChild(thresholdSection);

    // Auto-start and hide-empty-categories checkboxes share one row
    const checkboxRow = document.createElement("div");
    checkboxRow.className = "settings-section";
    checkboxRow.style.display = "flex";
    checkboxRow.style.gap = "12px";

    const autostartSection = document.createElement("div");
    autostartSection.style.flex = "1";
    autostartSection.style.minWidth = "0";

    const autostartWrapper = document.createElement("div");
    autostartWrapper.className = "settings-checkbox-wrapper";

    const autostartCheckbox = document.createElement("input");
    autostartCheckbox.type = "checkbox";
    autostartCheckbox.className = "settings-checkbox";
    autostartCheckbox.id = "autostart-checkbox";
    autostartWrapper.appendChild(autostartCheckbox);

    const autostartText = document.createElement("span");
    autostartText.textContent = t("Start with Windows");
    autostartWrapper.appendChild(autostartText);
    autostartSection.appendChild(autostartWrapper);
    checkboxRow.appendChild(autostartSection);

    const customWheelSection = document.createElement("div");
    customWheelSection.style.flex = "1";
    customWheelSection.style.minWidth = "0";

    const hideEmptyCategoriesWrapper = document.createElement("div");
    hideEmptyCategoriesWrapper.className = "settings-checkbox-wrapper";

    const hideEmptyCategoriesCheckbox = document.createElement("input");
    hideEmptyCategoriesCheckbox.type = "checkbox";
    hideEmptyCategoriesCheckbox.className = "settings-checkbox";
    hideEmptyCategoriesCheckbox.id = "hide-empty-categories-checkbox";
    hideEmptyCategoriesWrapper.appendChild(hideEmptyCategoriesCheckbox);

    const hideEmptyCategoriesText = document.createElement("span");
    hideEmptyCategoriesText.textContent = t("Hide empty categories");
    hideEmptyCategoriesWrapper.title = t("Hide empty categories in the custom mods wheel");
    hideEmptyCategoriesWrapper.appendChild(hideEmptyCategoriesText);
    customWheelSection.appendChild(hideEmptyCategoriesWrapper);
    checkboxRow.appendChild(customWheelSection);
    form.appendChild(checkboxRow);

    // Game path section
    const pathSection = document.createElement("div");
    pathSection.className = "settings-section";

    const pathLabel = document.createElement("label");
    pathLabel.className = "settings-label";
    pathLabel.textContent = t("League of Legends Game Path:");
    pathSection.appendChild(pathLabel);

    const pathInputWrapper = document.createElement("div");
    pathInputWrapper.style.display = "flex";
    pathInputWrapper.style.alignItems = "center";

    const pathInput = document.createElement("input");
    pathInput.type = "text";
    pathInput.className = "settings-input";
    pathInput.id = "game-path-input";
    pathInput.placeholder = "C:\\Riot Games\\League of Legends\\Game";
    pathInput.addEventListener("input", () => {
      updatePathStatus();
    });
    pathInputWrapper.appendChild(pathInput);

    const pathStatus = document.createElement("span");
    pathStatus.className = "settings-status";
    pathStatus.id = "path-status";
    pathStatus.textContent = "";
    pathInputWrapper.appendChild(pathStatus);
    pathSection.appendChild(pathInputWrapper);
    form.appendChild(pathSection);

    // Add / Manage custom mods dropdowns share one row, half width each
    const customModsRow = document.createElement("div");
    customModsRow.style.display = "flex";
    customModsRow.style.gap = "8px";
    customModsRow.style.marginTop = "8px";
    customModsRow.style.width = "100%";

    // Add custom mods dropdown
    const modsDropdownContainer = document.createElement("div");
    modsDropdownContainer.style.flex = "1";
    modsDropdownContainer.style.minWidth = "0";

    const modsDropdown = document.createElement("lol-uikit-framed-dropdown");
    modsDropdown.id = "add-custom-mods-dropdown";
    modsDropdown.className = "lol-publishing-locale-preference-dropdown";
    modsDropdown.setAttribute("tabindex", "0");
    modsDropdown.style.width = "100%";

    // Add placeholder option for header display (hidden in dropdown menu)
    const placeholderOption = document.createElement("lol-uikit-dropdown-option");
    placeholderOption.setAttribute("slot", "lol-uikit-dropdown-option");
    placeholderOption.setAttribute("value", "");
    placeholderOption.className = "framed-dropdown-type placeholder-option";
    placeholderOption.textContent = t("Add custom mods");
    placeholderOption.style.color = "#7d7d7d";
    placeholderOption.style.opacity = "0.7";
    placeholderOption.style.pointerEvents = "none";
    placeholderOption.style.cursor = "default";
    placeholderOption.setAttribute("selected", ""); // Show in header
    // Prevent any click events on the placeholder
    placeholderOption.addEventListener("click", (e) => {
      e.preventDefault();
      e.stopPropagation();
      e.stopImmediatePropagation();
      return false;
    }, true); // Use capture phase to catch early
    modsDropdown.appendChild(placeholderOption);

    const categories = [
      { id: "skins", name: "Skins" },
      { id: "maps", name: "Maps" },
      { id: "fonts", name: "Fonts" },
      { id: "announcers", name: "Announcers" },
      { id: "ui", name: "UI" },
      { id: "voiceover", name: "Voiceover" },
      { id: "loading_screen", name: "Loading Screen" },
      { id: "vfx", name: "VFX" },
      { id: "sfx", name: "SFX" },
      { id: "others", name: "Others" },
    ];

    categories.forEach((category) => {
      const option = document.createElement("lol-uikit-dropdown-option");
      option.setAttribute("slot", "lol-uikit-dropdown-option");
      option.setAttribute("value", category.id);
      option.className = "framed-dropdown-type";
      option.textContent = t(category.name);
      modsDropdown.appendChild(option);
    });

    // Function to aggressively remove focus and glow effects
    const removeFocusAndGlow = () => {
      // Blur the dropdown element
      if (document.activeElement === modsDropdown || modsDropdown.contains(document.activeElement)) {
        modsDropdown.blur();
      }

      // Blur any focused elements within the dropdown
      const focusedElement = modsDropdown.querySelector(':focus');
      if (focusedElement) {
        focusedElement.blur();
      }

      // Remove focus-related attributes and classes
      modsDropdown.removeAttribute('tabindex');
      modsDropdown.setAttribute('tabindex', '0');

      // Blur elements in shadow DOM if accessible
      const shadowRoot = modsDropdown.shadowRoot;
      if (shadowRoot) {
        const shadowFocused = shadowRoot.activeElement;
        if (shadowFocused) {
          shadowFocused.blur();
        }
        // Remove focus from all focusable elements in shadow DOM
        shadowRoot.querySelectorAll('*').forEach(el => {
          if (el === shadowRoot.activeElement || el.matches(':focus')) {
            el.blur();
          }
        });
      }

      // Do not blur document.activeElement globally here. The delayed cleanup
      // runs after opening dialogs too, so the active element may already be
      // the champion search input. Blurring it makes the first click appear
      // to be ignored and removes the caret from the input.
    };

    // Function to reset dropdown to placeholder and close it
    const resetDropdown = () => {
      // Remove active class to close dropdown
      modsDropdown.classList.remove("active");
      // Remove selected from all category options
      modsDropdown.querySelectorAll('lol-uikit-dropdown-option[value!=""]').forEach(opt => {
        opt.removeAttribute("selected");
      });
      // Reset to placeholder option for header display
      const placeholder = modsDropdown.querySelector('.placeholder-option');
      if (placeholder) {
        placeholder.setAttribute("selected", "");
        // Force the dropdown to use placeholder value
        if (modsDropdown.setAttribute) {
          modsDropdown.setAttribute("value", "");
        }
      }

      // Aggressively remove focus and glow effects
      removeFocusAndGlow();

      // Force reset again after a short delay to catch any framework updates
      setTimeout(() => {
        const placeholder = modsDropdown.querySelector('.placeholder-option');
        if (placeholder && !placeholder.hasAttribute('selected')) {
          placeholder.setAttribute("selected", "");
        }
        modsDropdown.querySelectorAll('lol-uikit-dropdown-option[value!=""]').forEach(opt => {
          opt.removeAttribute("selected");
        });
        // Remove focus again after framework updates
        removeFocusAndGlow();
      }, 10);
    };

    // Handle dropdown selection change - prevent showing selected value
    modsDropdown.addEventListener("change", (e) => {
      const selectedValue = e.target.value || e.detail?.value;
      if (selectedValue) {
        handleCategorySelection(selectedValue);
        // Immediately reset to placeholder before UI updates
        resetDropdown();
      }
    });

    // Handle click on options - prevent showing selected value
    modsDropdown.querySelectorAll('lol-uikit-dropdown-option').forEach((option) => {
      option.addEventListener("click", (e) => {
        e.stopPropagation();
        const categoryId = option.getAttribute("value");
        // Ignore placeholder option (empty value)
        if (categoryId) {
          // Prevent the option from being selected
          option.removeAttribute("selected");
          handleCategorySelection(categoryId);
          // Immediately reset to placeholder
          resetDropdown();
          // Remove focus immediately and after delays
          setTimeout(() => removeFocusAndGlow(), 0);
          setTimeout(() => removeFocusAndGlow(), 50);
          setTimeout(() => removeFocusAndGlow(), 100);
          setTimeout(() => removeFocusAndGlow(), 200);
        }
      }, true); // Use capture phase to intercept early
    });

    // Watch for any selected attribute changes and reset to placeholder
    const observer = new MutationObserver((mutations) => {
      mutations.forEach((mutation) => {
        if (mutation.type === 'attributes' && mutation.attributeName === 'selected') {
          const target = mutation.target;
          // If a category option (not placeholder) gets selected, reset it
          if (target.getAttribute('value') && target.getAttribute('value') !== '') {
            const placeholder = modsDropdown.querySelector('.placeholder-option');
            if (placeholder && !placeholder.hasAttribute('selected')) {
              // Remove selected from category option
              target.removeAttribute('selected');
              // Set placeholder as selected
              placeholder.setAttribute('selected', '');
            }
          }
        }
      });
    });

    // Observe all dropdown options for selected attribute changes
    modsDropdown.querySelectorAll('lol-uikit-dropdown-option').forEach((option) => {
      observer.observe(option, { attributes: true, attributeFilter: ['selected'] });
    });

    modsDropdownContainer.appendChild(modsDropdown);
    customModsRow.appendChild(modsDropdownContainer);
    form.appendChild(customModsRow);


    // Inject shadow DOM styles to override :host .ui-dropdown color
    let retryCount = 0;
    const MAX_RETRIES = 20;
    const injectShadowStyles = () => {
      const root = modsDropdown.shadowRoot;
      if (!root) {
        // Shadow root might not be ready yet, try again (up to MAX_RETRIES times)
        if (retryCount < MAX_RETRIES) {
          retryCount++;
          setTimeout(injectShadowStyles, 50);
        }
        return;
      }

      // Check if style already injected
      if (root.querySelector('style[data-rose-dropdown-color]')) {
        return;
      }

      const rootStyle = document.createElement("style");
      rootStyle.setAttribute("data-rose-dropdown-color", "true");
      rootStyle.textContent = `
        :host .ui-dropdown {
          color: #CDBE91 !important;
          font-size: 12px !important;
          font-weight: normal !important;
          line-height: 16px !important;
          letter-spacing: 0.025em !important;
          -webkit-font-smoothing: subpixel-antialiased !important;
        }
        
        /* Remove all glow effects when not focused */
        :host:not(:focus):not(:focus-within) .ui-dropdown,
        :host:not(:focus):not(:focus-within) * {
          filter: none !important;
          -webkit-filter: none !important;
          box-shadow: none !important;
          text-shadow: none !important;
          outline: none !important;
        }
      `;
      root.appendChild(rootStyle);
    };

    // Try to inject styles immediately and retry if shadow root isn't ready
    injectShadowStyles();

    // Remove focus/shine effect after clicking - use the comprehensive function
    modsDropdown.addEventListener("click", (e) => {
      // Only remove focus if clicking outside of options (on the button itself)
      if (!e.target.closest('lol-uikit-dropdown-option')) {
        setTimeout(() => removeFocusAndGlow(), 100);
      }
    });

    // Remove focus when mouse leaves the dropdown area
    modsDropdown.addEventListener("mouseleave", () => {
      // Only remove focus if dropdown is not active/open
      if (!modsDropdown.classList.contains('active')) {
        removeFocusAndGlow();
      }
    });

    // Also blur when dropdown closes
    modsDropdown.addEventListener("change", () => {
      setTimeout(() => removeFocusAndGlow(), 50);
      setTimeout(() => removeFocusAndGlow(), 150);
    });

    // Watch for when dropdown closes (active class removed) and remove focus
    const activeObserver = new MutationObserver((mutations) => {
      mutations.forEach((mutation) => {
        if (mutation.type === 'attributes' && mutation.attributeName === 'class') {
          // If active class was removed, ensure focus is removed
          if (!modsDropdown.classList.contains('active')) {
            removeFocusAndGlow();
            // Also remove focus after a delay to catch any late updates
            setTimeout(() => removeFocusAndGlow(), 50);
            setTimeout(() => removeFocusAndGlow(), 150);
          }
        }
      });
    });
    activeObserver.observe(modsDropdown, { attributes: true, attributeFilter: ['class'] });

    // Manage custom mods dropdown
    const manageDropdownContainer = document.createElement("div");
    manageDropdownContainer.style.flex = "1";
    manageDropdownContainer.style.minWidth = "0";

    const manageDropdown = document.createElement("lol-uikit-framed-dropdown");
    manageDropdown.id = "manage-custom-mods-dropdown";
    manageDropdown.className = "lol-publishing-locale-preference-dropdown";
    manageDropdown.setAttribute("tabindex", "0");
    manageDropdown.style.width = "100%";

    const managePlaceholderOption = document.createElement("lol-uikit-dropdown-option");
    managePlaceholderOption.setAttribute("slot", "lol-uikit-dropdown-option");
    managePlaceholderOption.setAttribute("value", "");
    managePlaceholderOption.setAttribute("selected", "");
    managePlaceholderOption.className = "placeholder-option framed-dropdown-type";
    managePlaceholderOption.textContent = t("Manage custom mods");
    managePlaceholderOption.addEventListener("click", (e) => {
      e.preventDefault();
      e.stopPropagation();
      e.stopImmediatePropagation();
      return false;
    }, true);
    manageDropdown.appendChild(managePlaceholderOption);

    // Offered first, and only while a mod needs a refresh (applyModsRefresh)
    const manageRefreshOption = document.createElement("lol-uikit-dropdown-option");
    manageRefreshOption.setAttribute("slot", "lol-uikit-dropdown-option");
    manageRefreshOption.setAttribute("value", "refresh");
    manageRefreshOption.className = "framed-dropdown-type rose-refresh-option";
    manageRefreshOption.textContent = t("Mods to refresh ({count})", { count: 0 });
    manageDropdown.appendChild(manageRefreshOption);

    const manageCategories = [
      { id: "skins", name: "Skins" },
      { id: "maps", name: "Maps" },
      { id: "fonts", name: "Fonts" },
      { id: "announcers", name: "Announcers" },
      { id: "ui", name: "UI" },
      { id: "voiceover", name: "Voiceover" },
      { id: "loading_screen", name: "Loading Screen" },
      { id: "vfx", name: "VFX" },
      { id: "sfx", name: "SFX" },
      { id: "others", name: "Others" },
    ];
    manageCategories.forEach((category) => {
      const option = document.createElement("lol-uikit-dropdown-option");
      option.setAttribute("slot", "lol-uikit-dropdown-option");
      option.setAttribute("value", category.id);
      option.className = "framed-dropdown-type";
      option.textContent = t(category.name);
      manageDropdown.appendChild(option);
    });

    // Listed alone when no mod is added yet; clicking it does nothing
    const manageNoModsOption = document.createElement("lol-uikit-dropdown-option");
    manageNoModsOption.setAttribute("slot", "lol-uikit-dropdown-option");
    manageNoModsOption.setAttribute("value", "");
    manageNoModsOption.className = "framed-dropdown-type rose-no-mods-option";
    manageNoModsOption.textContent = t("No custom mods added yet");
    manageNoModsOption.addEventListener("click", (e) => {
      e.preventDefault();
      e.stopPropagation();
      e.stopImmediatePropagation();
    }, true);
    manageDropdown.appendChild(manageNoModsOption);

    const removeManageFocusAndGlow = () => {
      if (document.activeElement === manageDropdown || manageDropdown.contains(document.activeElement)) {
        manageDropdown.blur();
      }
      const focusedEl = manageDropdown.querySelector(':focus');
      if (focusedEl) focusedEl.blur();
      manageDropdown.removeAttribute('tabindex');
      manageDropdown.setAttribute('tabindex', '0');
      const manageShadowRoot = manageDropdown.shadowRoot;
      if (manageShadowRoot && manageShadowRoot.activeElement) manageShadowRoot.activeElement.blur();
    };

    const resetManageDropdown = () => {
      manageDropdown.classList.remove("active");
      manageDropdown.querySelectorAll('lol-uikit-dropdown-option[value!=""]').forEach(opt => opt.removeAttribute("selected"));
      const managePh = manageDropdown.querySelector('.placeholder-option');
      if (managePh) {
        managePh.setAttribute("selected", "");
        manageDropdown.setAttribute("value", "");
      }
      removeManageFocusAndGlow();
      setTimeout(() => {
        const ph = manageDropdown.querySelector('.placeholder-option');
        if (ph && !ph.hasAttribute('selected')) ph.setAttribute("selected", "");
        manageDropdown.querySelectorAll('lol-uikit-dropdown-option[value!=""]').forEach(opt => opt.removeAttribute("selected"));
        removeManageFocusAndGlow();
      }, 10);
    };

    manageDropdown.addEventListener("change", (e) => {
      const selectedValue = e.target.value || e.detail?.value;
      if (selectedValue) {
        handleManageCategorySelection(selectedValue);
        resetManageDropdown();
      }
    });

    manageDropdown.querySelectorAll('lol-uikit-dropdown-option').forEach((option) => {
      option.addEventListener("click", (e) => {
        e.stopPropagation();
        const categoryId = option.getAttribute("value");
        if (categoryId) {
          option.removeAttribute("selected");
          handleManageCategorySelection(categoryId);
          resetManageDropdown();
          [0, 50, 100, 200].forEach(d => setTimeout(removeManageFocusAndGlow, d));
        }
      }, true);
    });

    const manageSelectedObserver = new MutationObserver((mutations) => {
      mutations.forEach((mutation) => {
        if (mutation.type === 'attributes' && mutation.attributeName === 'selected') {
          const target = mutation.target;
          if (target.getAttribute('value')) {
            const ph = manageDropdown.querySelector('.placeholder-option');
            if (ph && !ph.hasAttribute('selected')) {
              target.removeAttribute('selected');
              ph.setAttribute('selected', '');
            }
          }
        }
      });
    });
    manageDropdown.querySelectorAll('lol-uikit-dropdown-option').forEach(opt =>
      manageSelectedObserver.observe(opt, { attributes: true, attributeFilter: ['selected'] })
    );

    manageDropdownContainer.appendChild(manageDropdown);
    // How many mods need a refresh, on the corner of the control
    manageDropdownContainer.style.position = "relative";
    const manageRefreshBadge = document.createElement("div");
    manageRefreshBadge.id = "rose-manage-refresh-badge";
    manageDropdownContainer.appendChild(manageRefreshBadge);
    customModsRow.appendChild(manageDropdownContainer);
    applyManageCategories(manageDropdown);
    setTimeout(() => { applyModsRefresh(); requestModsRefreshState(); }, 0);

    let manageRetryCount = 0;
    const injectManageShadowStyles = () => {
      const root = manageDropdown.shadowRoot;
      if (!root) {
        if (manageRetryCount < MAX_RETRIES) { manageRetryCount++; setTimeout(injectManageShadowStyles, 50); }
        return;
      }
      if (root.querySelector('style[data-rose-dropdown-color]')) return;
      const s = document.createElement("style");
      s.setAttribute("data-rose-dropdown-color", "true");
      s.textContent = `
        :host .ui-dropdown {
          color: #CDBE91 !important;
          font-size: 12px !important;
          font-weight: normal !important;
          line-height: 16px !important;
          letter-spacing: 0.025em !important;
          -webkit-font-smoothing: subpixel-antialiased !important;
        }
        :host:not(:focus):not(:focus-within) .ui-dropdown,
        :host:not(:focus):not(:focus-within) * {
          filter: none !important;
          -webkit-filter: none !important;
          box-shadow: none !important;
          text-shadow: none !important;
          outline: none !important;
        }
      `;
      root.appendChild(s);
    };
    injectManageShadowStyles();

    manageDropdown.addEventListener("click", (e) => {
      if (!e.target.closest('lol-uikit-dropdown-option')) setTimeout(removeManageFocusAndGlow, 100);
    });
    manageDropdown.addEventListener("mouseleave", () => {
      if (!manageDropdown.classList.contains('active')) removeManageFocusAndGlow();
    });
    manageDropdown.addEventListener("change", () => {
      [50, 150].forEach(d => setTimeout(removeManageFocusAndGlow, d));
    });

    const manageActiveObserver = new MutationObserver((mutations) => {
      mutations.forEach((mutation) => {
        if (mutation.type === 'attributes' && mutation.attributeName === 'class') {
          if (!manageDropdown.classList.contains('active')) {
            removeManageFocusAndGlow();
            [50, 150].forEach(d => setTimeout(removeManageFocusAndGlow, d));
          }
        }
      });
    });
    manageActiveObserver.observe(manageDropdown, { attributes: true, attributeFilter: ['class'] });

    // Open logs folder button
    const logsButton = document.createElement("lol-uikit-flat-button-secondary");
    logsButton.id = "logs-folder-button";
    logsButton.textContent = t("Open Logs Folder");
    logsButton.style.marginTop = "8px";
    logsButton.style.width = "100%";
    logsButton.addEventListener("click", () => {
      openLogsFolder();
    });
    form.appendChild(logsButton);

    // Troubleshooting button (opens a small dialog with compact errors)
    const troubleshootButton = document.createElement("lol-uikit-flat-button-secondary");
    troubleshootButton.id = "troubleshoot-button";
    troubleshootButton.textContent = t("Troubleshooting");
    troubleshootButton.style.marginTop = "8px";
    troubleshootButton.style.width = "100%";
    troubleshootButton.addEventListener("click", () => {
      openDiagnosticsDialog();
    });
    form.appendChild(troubleshootButton);


    // Patch notes: what changed in this version, from its GitHub release
    const notesButton = document.createElement("lol-uikit-flat-button-secondary");
    notesButton.id = "patch-notes-button";
    notesButton.textContent = t("Patch notes");
    notesButton.style.marginTop = "8px";
    notesButton.style.width = "100%";
    notesButton.addEventListener("click", () => {
      openReleaseNotes();
    });
    form.appendChild(notesButton);

    // Open Pengu Loader UI button
    const penguUIButton = document.createElement("lol-uikit-flat-button-secondary");
    penguUIButton.id = "pengu-ui-button";
    penguUIButton.textContent = t("Open Pengu Loader UI");
    penguUIButton.style.marginTop = "8px";
    penguUIButton.style.width = "100%";
    penguUIButton.addEventListener("click", () => {
      openPenguLoaderUI();
    });
    form.appendChild(penguUIButton);

    // Save button (moved to last position)
    const saveButton = document.createElement("lol-uikit-flat-button-secondary");
    saveButton.id = "save-button";
    saveButton.textContent = t("Save");
    saveButton.style.marginTop = "8px";
    // At least its usual size, wider when the text is longer (other languages)
    saveButton.style.minWidth = "21%";
    saveButton.style.maxWidth = "100%";
    saveButton.addEventListener("click", () => {
      saveSettings();
    });
    form.appendChild(saveButton);

    // Links section
    const linksSection = document.createElement("div");
    linksSection.className = "settings-links";

    const discordLink = document.createElement("a");
    discordLink.className = "settings-link";
    discordLink.href = DISCORD_INVITE_URL;
    discordLink.target = "_blank";
    discordLink.textContent = "Discord";
    linksSection.appendChild(discordLink);

    const kofiLink = document.createElement("a");
    kofiLink.className = "settings-link";
    kofiLink.href = KOFI_URL;
    kofiLink.target = "_blank";
    kofiLink.textContent = "Ko-Fi";
    linksSection.appendChild(kofiLink);

    const githubLink = document.createElement("a");
    githubLink.className = "settings-link";
    githubLink.href = GITHUB_URL;
    githubLink.target = "_blank";
    githubLink.textContent = "GitHub";
    linksSection.appendChild(githubLink);

    form.appendChild(linksSection);

    flyoutContent.appendChild(form);
    flyoutFrame.appendChild(flyoutContent);
    panel.appendChild(flyoutFrame);

    // Setup slider interactions after form is added to DOM
    setTimeout(() => {
      setupSliderInteractions("threshold", thresholdSlider, thresholdButton, thresholdFill, thresholdValue, thresholdMin, thresholdMax, (value) => {
        return parseFloat(value) / 100;
      }, (value) => {
        return `${value.toFixed(2)} s`;
      });
    }, 100);

    settingsPanel = panel;

    // Recalculate position after adding to DOM to ensure accurate positioning
    _flyoutRepositionTimer = setTimeout(() => {
      // If panel was closed before this runs, do nothing.
      if (!settingsPanel || !document.getElementById(PANEL_ID)) return;
      const liveFlyout = document.getElementById(FLYOUT_ID);
      if (!liveFlyout) return;
      const updatedIconElement =
        navItem.querySelector(".menu-item-icon") ||
        navItem.querySelector(".menu-item-icon-wrapper") ||
        navItem;
      const updatedIconRect = updatedIconElement.getBoundingClientRect();
      liveFlyout.style.top = `${updatedIconRect.bottom + 45}px`;
      liveFlyout.style.left = `${updatedIconRect.left + updatedIconRect.width / 2
        }px`;
      liveFlyout.style.transform = "translateX(-50%)"; // Center the panel on the icon
    }, 0);

    // Request current settings and benchmark data
    requestSettings();
    requestDiagnostics();
    requestManageCategories();
  }

  function setupSliderInteractions(sliderId, slider, button, fill, valueDisplay, min, max, valueConverter, displayFormatter) {
    if (!slider || !button || !fill || !valueDisplay) return;

    let isHovered = false;
    let isDragging = false;

    const updateSlider = (rawValue) => {
      const value = Math.max(min, Math.min(max, rawValue));
      const percentage = ((value - min) / (max - min)) * 100;
      const sliderWidth = 400;
      const buttonWidth = 30;
      const maxPosition = sliderWidth - buttonWidth; // 370px max to keep button within bounds
      const buttonPosition = (percentage / 100) * maxPosition;

      if (isDragging) {
        button.style.transition = 'none';
        fill.style.transition = 'none';
      } else {
        button.style.transition = 'left 0.1s ease-out';
        fill.style.transition = 'width 0.1s ease-out, background 0.2s ease';
      }

      button.style.left = `${buttonPosition}px`;
      fill.style.width = `${buttonPosition}px`;

      const convertedValue = valueConverter(value);
      valueDisplay.textContent = displayFormatter(convertedValue);
      slider.value = value;

      // Maintain hover effects after slider update
      if (!isDragging) {
        updateHoverEffects();
      }
    };

    const updateHoverEffects = () => {
      if (isHovered || isDragging) {
        fill.style.background = isDragging
          ? 'linear-gradient(to right, #695625, #463714)'
          : 'linear-gradient(to right, #785a28 0%, #c89b3c 56%, #c8aa6e 100%)';
        button.style.backgroundPosition = isDragging ? '0 -60px' : '0 -30px';
      } else {
        fill.style.background = 'linear-gradient(to left, #695625, #463714)';
        button.style.backgroundPosition = '0 0';
      }
    };

    slider.addEventListener('input', (e) => {
      updateSlider(parseInt(e.target.value));
    });

    // Use the slider container for hover detection to be more precise
    const sliderContainer = slider.closest('.lol-settings-slider');
    if (sliderContainer) {
      sliderContainer.addEventListener('mouseenter', () => {
        isHovered = true;
        updateHoverEffects();
      });

      sliderContainer.addEventListener('mouseleave', () => {
        isHovered = false;
        updateHoverEffects();
      });

      // Also handle mouseover on child elements to ensure hover state is maintained
      const handleMouseOver = () => {
        if (!isHovered) {
          isHovered = true;
          updateHoverEffects();
        }
      };

      const handleMouseOut = (e) => {
        // Check if we're actually leaving the container
        const relatedTarget = e.relatedTarget;
        if (!relatedTarget || !sliderContainer.contains(relatedTarget)) {
          isHovered = false;
          updateHoverEffects();
        }
      };

      // Add listeners to all interactive child elements
      const buttonElement = sliderContainer.querySelector('.lol-uikit-slider-button');
      const trackElement = sliderContainer.querySelector('.lol-uikit-slider-base-track');

      if (buttonElement) {
        buttonElement.addEventListener('mouseover', handleMouseOver);
        buttonElement.addEventListener('mouseout', handleMouseOut);
      }

      if (trackElement) {
        trackElement.addEventListener('mouseover', handleMouseOver);
        trackElement.addEventListener('mouseout', handleMouseOut);
      }
    }

    const handleMouseMove = (e) => {
      if (!isDragging) return;

      const sliderRect = slider.getBoundingClientRect();
      const x = Math.max(0, Math.min(sliderRect.width, e.clientX - sliderRect.left));
      const percentage = x / sliderRect.width;
      const value = Math.round(percentage * (max - min) + min);

      updateSlider(value);
    };

    const cleanupDragging = () => {
      if (!isDragging) return;

      isDragging = false;
      updateHoverEffects();

      button.style.transition = 'left 0.1s ease-out';
      fill.style.transition = 'width 0.1s ease-out, background 0.2s ease';

      document.removeEventListener('mousemove', handleMouseMove);
      document.removeEventListener('mouseup', cleanupDragging);
      document.removeEventListener('mouseleave', cleanupDragging);
    };

    button.addEventListener('mousedown', (e) => {
      isDragging = true;
      updateHoverEffects();
      e.preventDefault();

      button.style.transition = 'none';
      fill.style.transition = 'none';

      document.addEventListener('mousemove', handleMouseMove);
      document.addEventListener('mouseup', cleanupDragging);
      document.addEventListener('mouseleave', cleanupDragging);
    });

    const track = slider.closest('.lol-settings-slider')?.querySelector('.lol-uikit-slider-base-track');
    if (track) {
      track.addEventListener('click', (e) => {
        const sliderRect = slider.getBoundingClientRect();
        const x = Math.max(0, Math.min(sliderRect.width, e.clientX - sliderRect.left));
        const percentage = x / sliderRect.width;
        const value = Math.round(percentage * (max - min) + min);

        updateSlider(value);
      });
    }

    // Initialize position
    updateSlider(parseInt(slider.value));
  }

  function updateSettingsForm() {
    const thresholdSlider = document.getElementById("threshold-slider");
    const thresholdValue = document.getElementById("threshold-value");
    const thresholdButton = thresholdSlider?.closest('.lol-settings-slider')?.querySelector('.lol-uikit-slider-button');
    const thresholdFill = thresholdSlider?.closest('.lol-settings-slider')?.querySelector('.lol-uikit-slider-fill');
    const autostartCheckbox = document.getElementById("autostart-checkbox");
    const hideEmptyCategoriesCheckbox = document.getElementById("hide-empty-categories-checkbox");
    const pathInput = document.getElementById("game-path-input");

    if (thresholdSlider && thresholdValue && thresholdButton && thresholdFill) {
      const sliderValue = Math.round(currentSettings.threshold * 100);
      thresholdSlider.value = sliderValue;
      thresholdValue.textContent = `${currentSettings.threshold.toFixed(2)} s`;
      const min = parseInt(thresholdSlider.min || String(Math.round(THRESHOLD_MIN_S * 100)), 10);
      const max = parseInt(thresholdSlider.max || String(Math.round(THRESHOLD_MAX_S * 100)), 10);
      const percentage = ((sliderValue - min) / (max - min)) * 100;
      const maxPosition = 400 - 30; // 370px max
      const buttonPosition = (percentage / 100) * maxPosition;
      // A value Rose sends is shown at once: only a drag animates the knob
      const transitions = [thresholdButton.style.transition, thresholdFill.style.transition];
      thresholdButton.style.transition = "none";
      thresholdFill.style.transition = "none";
      thresholdButton.style.left = `${buttonPosition}px`;
      thresholdFill.style.width = `${buttonPosition}px`;
      void thresholdButton.offsetWidth; // the position applies before the transitions come back
      thresholdButton.style.transition = transitions[0];
      thresholdFill.style.transition = transitions[1];
    }

    if (autostartCheckbox) {
      autostartCheckbox.checked = currentSettings.autostart;
    }

    if (hideEmptyCategoriesCheckbox) {
      hideEmptyCategoriesCheckbox.checked = currentSettings.hideEmptyCategories;
    }

    if (pathInput) {
      pathInput.value = currentSettings.gamePath || "";
      // Update status based on validation result from settings data
      const pathStatus = document.getElementById("path-status");
      if (pathStatus) {
        const path = pathInput.value.trim();
        if (path.length === 0) {
          pathStatus.textContent = "";
        } else if (currentSettings.gamePathValid) {
          pathStatus.textContent = "✅";
        } else {
          // Request validation for the loaded path
          requestPathValidation(path);
        }
      }
    }

    // Update version badge
    const versionBadge = document.getElementById("rose-version-badge");
    if (versionBadge && currentSettings.version) {
      versionBadge.textContent = `v${currentSettings.version}`;
    }
  }

  function updatePathStatus() {
    const pathInput = document.getElementById("game-path-input");
    const pathStatus = document.getElementById("path-status");

    if (!pathInput || !pathStatus) {
      return;
    }

    const path = pathInput.value.trim();
    if (path.length === 0) {
      pathStatus.textContent = "";
      return;
    }

    // Show loading indicator while validating
    pathStatus.textContent = "⏳";

    // Clear any existing timeout
    if (pathValidationTimeout) {
      clearTimeout(pathValidationTimeout);
    }

    // Debounce validation request (wait 500ms after user stops typing)
    pathValidationTimeout = setTimeout(() => {
      requestPathValidation(path);
    }, 500);
  }

  function requestPathValidation(path) {
    if (!path || !path.trim()) {
      return;
    }

    if (bridge) bridge.send({
      type: "path-validate",
      gamePath: path.trim(),
    });
  }

  function requestSettings() {
    if (bridge) bridge.send({
      type: "settings-request",
    });
  }

  function saveSettings() {
    const thresholdSlider = document.getElementById("threshold-slider");
    const autostartCheckbox = document.getElementById("autostart-checkbox");
    const hideEmptyCategoriesCheckbox = document.getElementById("hide-empty-categories-checkbox");
    const pathInput = document.getElementById("game-path-input");

    const threshold = thresholdSlider
      ? parseFloat(thresholdSlider.value) / 100
      : THRESHOLD_DEFAULT_S;
    const autostart = autostartCheckbox ? autostartCheckbox.checked : false;
    const hideEmptyCategories = hideEmptyCategoriesCheckbox ? hideEmptyCategoriesCheckbox.checked : false;
    const gamePath = pathInput ? pathInput.value.trim() : "";

    const clampedThreshold = Math.max(THRESHOLD_MIN_S, Math.min(THRESHOLD_MAX_S, threshold));

    // Track what we're trying to save; we only clear warnings after the save succeeds.
    _pendingSave = { threshold: clampedThreshold };

    if (bridge) bridge.send({
      type: "settings-save",
      threshold: clampedThreshold,
      autostart: autostart,
      hideEmptyCategories: hideEmptyCategories,
      gamePath: gamePath,
    });

    log("info", "Settings save requested", {
      threshold: clampedThreshold,
      autostart,
      hideEmptyCategories,
      gamePath,
    });
  }

  function openAddCustomModsDialog() {
    createCategorySelectionDialog();
    log("info", "Add custom mods dialog opened");
  }

  function createCategorySelectionDialog() {
    // Remove existing dialog if any
    const existingDialog = document.getElementById("add-custom-mods-dialog");
    if (existingDialog) {
      existingDialog.remove();
    }

    // Create dialog container
    const dialog = document.createElement("div");
    dialog.id = "add-custom-mods-dialog";
    dialog.style.position = "fixed";
    dialog.style.top = "0";
    dialog.style.left = "0";
    dialog.style.width = "100%";
    dialog.style.height = "100%";
    dialog.style.zIndex = "10001";
    dialog.style.pointerEvents = "none";
    document.body.appendChild(dialog);

    // Create backdrop
    const backdrop = document.createElement("div");
    backdrop.className = "backdrop";
    backdrop.addEventListener("click", (e) => {
      if (e.target === backdrop) {
        closeCategoryDialog();
      }
    });
    dialog.appendChild(backdrop);

    // Create flyout frame
    let flyoutFrame;
    try {
      flyoutFrame = document.createElement("lol-uikit-flyout-frame");
      flyoutFrame.id = "add-custom-mods-flyout";
      flyoutFrame.className = "flyout";
      flyoutFrame.setAttribute("orientation", "center");
      flyoutFrame.setAttribute("animated", "true");
      flyoutFrame.setAttribute("show", "true");
    } catch (e) {
      log("debug", "Could not create custom element, using div", e);
      flyoutFrame = document.createElement("div");
      flyoutFrame.id = "add-custom-mods-flyout";
      flyoutFrame.className = "flyout";
    }

    flyoutFrame.style.position = "absolute";
    flyoutFrame.style.top = "50%";
    flyoutFrame.style.left = "50%";
    flyoutFrame.style.transform = "translate(-50%, -50%)";
    flyoutFrame.style.zIndex = "10002";
    flyoutFrame.style.pointerEvents = "all";

    // Create flyout content
    let flyoutContent;
    try {
      flyoutContent = document.createElement("lc-flyout-content");
    } catch (e) {
      log("debug", "Could not create lc-flyout-content, using div", e);
      flyoutContent = document.createElement("div");
      flyoutContent.className = "lc-flyout-content";
    }

    // Title
    const title = document.createElement("div");
    title.className = "settings-title";
    title.textContent = t("Add Custom Mods");
    flyoutContent.appendChild(title);

    // Category buttons container
    const categoriesContainer = document.createElement("div");
    categoriesContainer.style.display = "flex";
    categoriesContainer.style.flexDirection = "column";
    categoriesContainer.style.gap = "10px";

    const categories = [
      { id: "skins", name: "Skins" },
      { id: "maps", name: "Maps" },
      { id: "fonts", name: "Fonts" },
      { id: "announcers", name: "Announcers" },
      { id: "ui", name: "UI" },
      { id: "voiceover", name: "Voiceover" },
      { id: "loading_screen", name: "Loading Screen" },
      { id: "vfx", name: "VFX" },
      { id: "sfx", name: "SFX" },
      { id: "others", name: "Others" },
    ];

    categories.forEach((category) => {
      const categoryButton = document.createElement("lol-uikit-flat-button-secondary");
      categoryButton.textContent = t(category.name);
      categoryButton.style.width = "100%";
      categoryButton.style.padding = "12px";
      categoryButton.addEventListener("click", () => {
        handleCategorySelection(category.id);
      });
      categoriesContainer.appendChild(categoryButton);
    });

    flyoutContent.appendChild(categoriesContainer);
    flyoutFrame.appendChild(flyoutContent);
    dialog.appendChild(flyoutFrame);

    // Prevent click from closing
    flyoutFrame.addEventListener("click", (e) => {
      e.stopPropagation();
    });
  }

  function closeCategoryDialog() {
    const dialog = document.getElementById("add-custom-mods-dialog");
    if (dialog) {
      dialog.remove();
    }
  }

  function handleCategorySelection(category) {
    closeCategoryDialog();

    if (category === "skins") {
      // Open champion selection for skins
      openChampionSelection();
    } else if (category === "maps") {
      // A map mod is for one map: picked first, as a skin's champion and skin are
      openMapSelection();
    } else {
      // Let the backend open the native mod-file picker for other categories.
      if (bridge) bridge.send({
        type: "add-custom-mods-category-selected",
        category: category,
      });
      log("info", `Category selected: ${category}`);
    }
  }

  // ==================== Add a map mod: the map it is for ====================

  function openMapSelection() {
    createModsListDialog("map-selection-dialog", t("Select a map"), openAddCustomModsDialog, null);
    if (bridge) bridge.send({ type: "request-game-maps" });
  }

  // The game's maps, by the names the client gives them: one is picked, then the mod's file
  function handleGameMapsResponse(payload) {
    const listContainer = document.getElementById("map-selection-dialog-list");
    if (!listContainer) return;
    const maps = Array.isArray(payload.maps) ? payload.maps : [];
    listContainer.innerHTML = "";
    const grid = document.createElement("div");
    grid.className = "rose-map-grid";
    listContainer.appendChild(grid);
    maps.forEach((map) => {
      const option = document.createElement("button");
      option.type = "button";
      option.className = "rose-map-card";

      // The client's emblem of the map's game mode, and the lit one on hover
      const emblem = document.createElement("div");
      emblem.className = "rose-map-emblem";
      [["is-default", map.icon], ["is-hover", map.iconHover]].forEach(([kind, src]) => {
        if (!src) return;
        const img = document.createElement("img");
        img.className = kind + (kind === "is-default" && map.iconHover ? " has-hover" : "");
        img.src = src;
        img.alt = "";
        img.onerror = function () { this.remove(); };
        emblem.appendChild(img);
      });
      option.appendChild(emblem);

      const name = document.createElement("div");
      name.className = "rose-map-name";
      name.textContent = map.name || `Map ${map.id}`;
      option.appendChild(name);

      option.addEventListener("click", (e) => {
        e.stopPropagation();
        const dialog = document.getElementById("map-selection-dialog");
        if (dialog) dialog.remove();
        if (bridge) bridge.send({
          type: "add-custom-mods-category-selected",
          category: "maps",
          mapId: map.id,
        });
        log("info", `Map selected for a map mod: ${map.id}`);
      });
      grid.appendChild(option);
    });
  }

  function openChampionSelection(mode) {
    window.__roseChampionSelectionMode = mode === "manage" ? "manage" : "add";

    // Remove existing dialog if any
    const existingDialog = document.getElementById("champion-selection-dialog");
    if (existingDialog) {
      existingDialog.remove();
    }

    // Dialog is the backdrop itself — no extra wrapper
    const dialog = document.createElement("div");
    dialog.id = "champion-selection-dialog";
    dialog.addEventListener("click", (e) => {
      if (e.target === dialog) {
        closeChampionSelection();
      }
    });
    document.body.appendChild(dialog);

    // Create flyout frame
    const flyoutFrame = document.createElement("div");
    flyoutFrame.id = "champion-selection-flyout";
    flyoutFrame.className = "flyout";
    flyoutFrame.style.maxHeight = "75vh";
    flyoutFrame.style.width = "700px";
    flyoutFrame.style.overflowY = "hidden";
    flyoutFrame.style.overflowX = "hidden";
    flyoutFrame.addEventListener("click", (e) => e.stopPropagation());

    // Create flyout content
    const flyoutContent = document.createElement("div");
    flyoutContent.className = "lc-flyout-content";

    // Header with back button and title
    const header = document.createElement("div");
    header.className = "dialog-header";

    // Back button
    const backButton = document.createElement("button");
    backButton.className = "back-button";
    backButton.innerHTML = '<svg viewBox="0 0 24 24"><polyline points="15 18 9 12 15 6"></polyline></svg>';
    backButton.setAttribute("aria-label", t("Go back"));
    backButton.addEventListener("click", () => {
      closeChampionSelection();
    });
    header.appendChild(backButton);

    // Title text
    const titleWrapper = document.createElement("div");
    titleWrapper.className = "dialog-title-wrapper";
    titleWrapper.textContent = window.__roseChampionSelectionMode === "manage"
      ? t("Manage Mods - Select Champion")
      : t("Select Champion");
    header.appendChild(titleWrapper);

    flyoutContent.appendChild(header);

    // Search input using League UI component
    const searchContainer = document.createElement("div");
    searchContainer.className = "settings-section";

    let flatInput;
    try {
      flatInput = document.createElement("lol-uikit-flat-input");
    } catch (e) {
      flatInput = document.createElement("div");
      flatInput.className = "lol-uikit-flat-input";
    }
    flatInput.className = "champion-search-input";
    flyoutContent.style.width = "700px";

    const searchInput = document.createElement("input");
    searchInput.type = "search";
    searchInput.name = "champion_search";
    searchInput.id = "champion-search-input";
    searchInput.placeholder = t("Search champions...");
    searchInput.autocomplete = "off";
    searchInput.autocorrect = "off";
    searchInput.autocapitalize = "off";
    searchInput.spellcheck = "false";

    flatInput.appendChild(searchInput);
    searchContainer.appendChild(flatInput);
    flyoutContent.appendChild(searchContainer);

    // Loading indicator
    const loadingIndicator = document.createElement("div");
    loadingIndicator.id = "champion-loading";
    loadingIndicator.textContent = t("Loading champions...");
    loadingIndicator.style.color = "#cdbe91";
    loadingIndicator.style.textAlign = "center";
    loadingIndicator.style.padding = "20px";
    loadingIndicator.style.fontFamily = '"Beaufort for LOL", serif';
    flyoutContent.appendChild(loadingIndicator);

    // Champions grid wrapper
    const championsGridWrapper = document.createElement("div");
    championsGridWrapper.id = "champions-grid-wrapper";
    championsGridWrapper.style.overflowY = "auto";
    championsGridWrapper.style.overflowX = "hidden";
    championsGridWrapper.style.maxHeight = "45vh";
    championsGridWrapper.style.marginTop = "12px";

    // Champions grid container
    const championsGrid = document.createElement("div");
    championsGrid.id = "champions-grid";
    championsGridWrapper.appendChild(championsGrid);
    flyoutContent.appendChild(championsGridWrapper);

    flyoutFrame.appendChild(flyoutContent);
    dialog.appendChild(flyoutFrame);

    // Request champions list
    if (bridge) bridge.send({
      type: "add-custom-mods-champion-selected",
      action: "list",
      withModsOnly: window.__roseChampionSelectionMode === "manage",
    });

    // Search functionality
    searchInput.addEventListener("input", (e) => {
      const searchTerm = e.target.value.toLowerCase().trim();
      const allChampions = window.__roseAllChampions || [];
      const filtered = allChampions.filter((champ) =>
        champ.name.toLowerCase().includes(searchTerm)
      );
      renderChampionsGrid(filtered);
    });

    // Store render function for bridge response
    window.__roseChampionRenderer = renderChampionsGrid;
  }

  function closeChampionSelection() {
    const dialog = document.getElementById("champion-selection-dialog");
    if (dialog) {
      dialog.remove();
    }
    delete window.__roseChampionRenderer;
    delete window.__roseAllChampions;
  }

  function renderChampionsGrid(champions) {
    const championsGrid = document.getElementById("champions-grid");
    if (!championsGrid) return;

    championsGrid.innerHTML = "";

    if (champions.length === 0) {
      championsGrid.innerHTML = `<div style="grid-column: 1 / -1; color: #cdbe91; text-align: center; padding: 20px; font-family: 'Beaufort for LOL', serif;">${escapeHtml(t("No champions found matching your search."))}</div>`;
      return;
    }

    champions.forEach((champion) => {
      const card = document.createElement("div");
      card.className = "champion-card";

      const img = document.createElement("img");
      img.src = `/lol-game-data/assets/v1/champion-icons/${champion.id}.png`;
      img.alt = champion.name;
      img.loading = "lazy";
      img.onerror = function () { this.style.display = "none"; };
      card.appendChild(img);

      const name = document.createElement("div");
      name.className = "champion-name";
      name.textContent = champion.name;
      card.appendChild(name);

      card.addEventListener("click", () => handleChampionSelection(champion.id));
      championsGrid.appendChild(card);
    });
  }

  function handleChampionSelection(championId) {
    const mode = window.__roseChampionSelectionMode === "manage" ? "manage" : "add";
    closeChampionSelection();
    if (mode === "manage") {
      openChampionModsList(championId);
      log("info", "Champion selected for mod management: champion=" + championId);
    } else {
      openSkinSelection(championId);
      log("info", "Champion selected for custom mods: champion=" + championId);
    }
  }

  function openSkinSelection(championId) {
    // Remove existing dialog if any
    const existingDialog = document.getElementById("skin-selection-dialog");
    if (existingDialog) {
      existingDialog.remove();
    }

    // Dialog is the backdrop itself
    const dialog = document.createElement("div");
    dialog.id = "skin-selection-dialog";
    dialog.addEventListener("click", (e) => {
      if (e.target === dialog) {
        closeSkinSelection();
      }
    });
    document.body.appendChild(dialog);

    // Create flyout frame
    const flyoutFrame = document.createElement("div");
    flyoutFrame.id = "skin-selection-flyout";
    flyoutFrame.className = "flyout";
    flyoutFrame.style.maxHeight = "75vh";
    flyoutFrame.style.height = "75vh";
    flyoutFrame.style.width = "700px";
    flyoutFrame.style.boxSizing = "border-box";
    flyoutFrame.style.overflowY = "hidden";
    flyoutFrame.style.overflowX = "hidden";
    flyoutFrame.addEventListener("click", (e) => e.stopPropagation());

    // Create flyout content
    const flyoutContent = document.createElement("div");
    flyoutContent.className = "lc-flyout-content";
    flyoutContent.style.display = "flex";
    flyoutContent.style.flexDirection = "column";
    flyoutContent.style.height = "100%";
    flyoutContent.style.boxSizing = "border-box";

    // Header with back button and title
    const header = document.createElement("div");
    header.className = "dialog-header";
    header.id = "skin-selection-header";

    // Back button
    const backButton = document.createElement("button");
    backButton.className = "back-button";
    backButton.innerHTML = '<svg viewBox="0 0 24 24"><polyline points="15 18 9 12 15 6"></polyline></svg>';
    backButton.setAttribute("aria-label", t("Go back"));
    backButton.addEventListener("click", (e) => {
      e.stopPropagation();
      closeSkinSelection();
      openChampionSelection();
    });
    header.appendChild(backButton);

    // Title text
    const titleWrapper = document.createElement("div");
    titleWrapper.className = "dialog-title-wrapper";
    titleWrapper.textContent = t("Select Skins & Chromas");
    header.appendChild(titleWrapper);

    flyoutContent.appendChild(header);

    // Loading indicator
    const loadingIndicator = document.createElement("div");
    loadingIndicator.id = "skin-loading";
    loadingIndicator.textContent = t("Loading skins...");
    loadingIndicator.style.color = "#cdbe91";
    loadingIndicator.style.textAlign = "center";
    loadingIndicator.style.padding = "20px";
    loadingIndicator.style.fontFamily = '"Beaufort for LOL", serif';
    flyoutContent.appendChild(loadingIndicator);

    // Skins list container
    const skinsList = document.createElement("div");
    skinsList.style.overflowY = "auto";
    skinsList.style.overflowX = "hidden";
    skinsList.id = "skins-list";
    skinsList.style.flex = "1 1 auto";
    skinsList.style.minHeight = "0";
    skinsList.style.maxHeight = "none";

    // Create inner container for flex layout
    const skinsListContainer = document.createElement("div");
    skinsListContainer.className = "skins-list-container";
    skinsList.appendChild(skinsListContainer);

    flyoutContent.appendChild(skinsList);

    const selectionActions = document.createElement("div");
    selectionActions.id = "skin-selection-actions";
    selectionActions.style.flex = "0 0 auto";

    const selectionCount = document.createElement("span");
    selectionCount.id = "skin-selection-count";
    selectionCount.textContent = t("{count} targets selected", { count: 0 });
    selectionActions.appendChild(selectionCount);

    const confirmButton = document.createElement("button");
    confirmButton.id = "skin-selection-confirm";
    confirmButton.type = "button";
    confirmButton.textContent = t("Confirm & Select Mod");
    confirmButton.disabled = true;
    confirmButton.addEventListener("click", (e) => {
      e.stopPropagation();
      confirmSkinSelection(championId);
    });
    selectionActions.appendChild(confirmButton);
    flyoutContent.appendChild(selectionActions);

    flyoutFrame.appendChild(flyoutContent);
    dialog.appendChild(flyoutFrame);

    window.__roseSelectedSkinIds = new Set();

    // Request skins for champion
    if (bridge) bridge.send({
      type: "add-custom-mods-skin-selected",
      action: "list",
      championId: championId,
    });

    // Store champion ID for later use
    window.__roseSelectedChampionId = championId;
  }

  function closeSkinSelection() {
    const dialog = document.getElementById("skin-selection-dialog");
    if (dialog) {
      dialog.remove();
    }
    delete window.__roseSelectedChampionId;
  }

  function updateSkinSelectionUI() {
    const selectedSkinIds = window.__roseSelectedSkinIds || new Set();
    document.querySelectorAll("#skins-list [data-target-skin-id]").forEach((option) => {
      const skinId = Number(option.dataset.targetSkinId);
      const selected = selectedSkinIds.has(skinId);
      if (option.classList.contains("skin-option")) {
        option.classList.toggle("selected", selected);
      } else {
        option.classList.toggle("target-selected", selected);
      }
      option.setAttribute("aria-pressed", selected ? "true" : "false");
    });

    document.querySelectorAll("#skins-list .skin-card").forEach((card) => {
      const selected = Array.from(card.querySelectorAll("[data-target-skin-id]")).some(
        (option) => selectedSkinIds.has(Number(option.dataset.targetSkinId))
      );
      card.classList.toggle("selected", selected);
    });

    const selectionCount = document.getElementById("skin-selection-count");
    if (selectionCount) {
      const count = selectedSkinIds.size;
      selectionCount.textContent = count === 1 ? t("{count} target selected", { count }) : t("{count} targets selected", { count });
    }

    const confirmButton = document.getElementById("skin-selection-confirm");
    if (confirmButton) {
      confirmButton.disabled = selectedSkinIds.size === 0;
    }
  }

  function handleSkinSelection(championId, skinId) {
    const selectedSkinIds = window.__roseSelectedSkinIds || new Set();
    const numericSkinId = Number(skinId);
    if (!Number.isFinite(numericSkinId) || numericSkinId <= 0) return;

    if (selectedSkinIds.has(numericSkinId)) {
      selectedSkinIds.delete(numericSkinId);
    } else {
      selectedSkinIds.add(numericSkinId);
    }
    window.__roseSelectedSkinIds = selectedSkinIds;
    updateSkinSelectionUI();
    log("info", `Skin selection toggled: champion=${championId}, skin=${numericSkinId}`);
  }

  function confirmSkinSelection(championId) {
    const selectedSkinIds = Array.from(window.__roseSelectedSkinIds || []);
    if (selectedSkinIds.length === 0) return;

    closeSkinSelection();
    if (bridge) bridge.send({
      type: "add-custom-mods-skin-selected",
      action: "create",
      championId: championId,
      skinIds: selectedSkinIds,
    });
    log("info", `Skin selection confirmed: champion=${championId}, skins=${selectedSkinIds.join(",")}`);
  }

  // ==================== Manage Custom Mods (delete) ====================

  const MANAGE_MOD_CATEGORIES = [
    { id: "skins", name: "Skins" },
    { id: "maps", name: "Maps" },
    { id: "fonts", name: "Fonts" },
    { id: "announcers", name: "Announcers" },
    { id: "ui", name: "UI" },
    { id: "voiceover", name: "Voiceover" },
    { id: "loading_screen", name: "Loading Screen" },
    { id: "vfx", name: "VFX" },
    { id: "sfx", name: "SFX" },
    { id: "others", name: "Others" },
  ];

  // -- Mods to refresh: those prepared for another game version (a game or
  // Rose update since). Nothing is prepared at startup: Manage custom mods
  // warns of them (a badge, and "Mods to refresh" first in its menu), they
  // cannot be selected, and are refreshed when the user asks, outside champ select

  function requestModsRefreshState() {
    // Asked whether the settings are open or not: the Rose icon shows it
    if (bridge) bridge.send({ type: "request-mods-refresh-state" });
  }

  function staleModIds() {
    return new Set((modsRefreshState.mods || []).map((mod) => String(mod.id)));
  }

  function refreshMods(ids) {
    if (!bridge || modsRefreshState.running || !modsRefreshState.allowed) return;
    const all = !ids;
    modsRefreshing = new Set(all ? staleModIds() : ids.map(String));
    modsRefreshState = { ...modsRefreshState, running: true };
    modsRefreshOverlayHidden = false;
    showModsRefreshLoading({ done: 0, total: modsRefreshing.size, name: "", stopping: false });
    applyModsRefresh();
    bridge.send(all ? { type: "refresh-mods", all: true } : { type: "refresh-mods", ids });
  }

  // The loading shown while mods are refreshed, like the one of a mod being
  // added: the mod it is on, how many are done, and Stop when there are
  // several (the one being refreshed is finished first: Rose says when)
  let modsRefreshTimer = null;

  function showModsRefreshLoading(progress) {
    if (modsRefreshOverlayHidden) return;
    let overlay = document.getElementById("rose-mods-refresh-loading");
    if (overlay && overlay.classList.contains("is-done")) {
      hideModsRefreshLoading();
      overlay = null;
    }
    if (!overlay) {
      overlay = document.createElement("div");
      overlay.id = "rose-mods-refresh-loading";
      const card = document.createElement("div");
      card.className = "rose-mod-import-card";
      card.setAttribute("role", "status");
      const spinner = document.createElement("div");
      spinner.className = "rose-mod-import-spinner";
      const title = document.createElement("div");
      title.className = "rose-mod-import-title";
      const name = document.createElement("div");
      name.className = "rose-mod-import-file";
      const count = document.createElement("div");
      count.className = "rose-mods-refresh-count";
      const bar = document.createElement("div");
      bar.className = "rose-mods-refresh-bar";
      bar.appendChild(document.createElement("div"));
      const stop = document.createElement("button");
      stop.type = "button";
      stop.className = "rose-mod-import-close rose-mods-refresh-stop";
      stop.textContent = t("Stop");
      stop.addEventListener("click", () => {
        stop.disabled = true;
        overlay.dataset.stopping = "1";
        if (bridge) bridge.send({ type: "stop-mods-refresh" });
        showModsRefreshLoading({ ...JSON.parse(overlay.dataset.progress || "{}"), stopping: true });
      });
      card.append(spinner, title, name, count, bar, stop);
      overlay.appendChild(card);
      document.body.appendChild(overlay);
    }
    const total = Math.max(1, Number(progress?.total) || 1);
    const done = Math.min(total, Math.max(0, Number(progress?.done) || 0));
    const modName = String(progress?.name || "");
    const stopping = Boolean(progress?.stopping) || overlay.dataset.stopping === "1";
    overlay.dataset.progress = JSON.stringify({ done, total, name: modName });
    const several = total > 1;
    overlay.querySelector(".rose-mod-import-title").textContent = stopping
      ? (modName ? t("Finishing {name}, then stopping...", { name: modName }) : t("Stopping..."))
      : several ? t("Refreshing mods...") : t("Refreshing...");
    const name = overlay.querySelector(".rose-mod-import-file");
    name.textContent = stopping ? "" : modName;
    name.title = modName;
    name.style.display = name.textContent ? "" : "none";
    const count = overlay.querySelector(".rose-mods-refresh-count");
    count.textContent = t("{done} of {total} done", { done, total });
    count.style.display = several ? "" : "none";
    const bar = overlay.querySelector(".rose-mods-refresh-bar");
    bar.style.display = several ? "" : "none";
    bar.firstChild.style.width = `${Math.round((100 * done) / total)}%`;
    const stop = overlay.querySelector(".rose-mods-refresh-stop");
    stop.style.display = several ? "" : "none";
    stop.disabled = stopping;
  }

  function showModsRefreshDone(payload) {
    const overlay = document.getElementById("rose-mods-refresh-loading");
    if (!overlay || overlay.classList.contains("is-done")) return;
    const failed = Array.isArray(payload?.failed) ? payload.failed : [];
    const refreshed = Number(payload?.refreshed) || 0;
    const total = Number(payload?.total) || refreshed + failed.length;
    const left = Math.max(0, total - refreshed - failed.length);
    overlay.classList.add("is-done");
    if (failed.length || payload?.error) overlay.classList.add("has-errors");
    const nothing = !refreshed && (failed.length || payload?.error);
    overlay.querySelector(".rose-mod-import-spinner").outerHTML = nothing
      ? '<span class="rose-mod-import-error" aria-hidden="true">!</span>'
      : '<svg class="rose-mod-import-check" viewBox="0 0 52 52"><circle cx="26" cy="26" r="24"></circle><path d="M15 27l7 7 15-15"></path></svg>';
    overlay.querySelector(".rose-mod-import-title").textContent = nothing
      ? t("Refresh failed")
      : payload?.stopped
        ? t("Stopped: {done} of {total} mods refreshed", { done: refreshed, total })
        : refreshed === 1 ? t("1 mod refreshed") : t("{count} mods refreshed", { count: refreshed });
    overlay.querySelectorAll(".rose-mod-import-file, .rose-mods-refresh-count, .rose-mods-refresh-bar, .rose-mods-refresh-stop")
      .forEach((element) => element.remove());

    const card = overlay.querySelector(".rose-mod-import-card");
    const lines = failed.map((name) => ({ className: "is-error", text: t("Could not refresh {name}", { name }) }));
    if (payload?.error) lines.push({ className: "is-error", text: t(payload.error) });
    if (payload?.stoppedBy === "phase" && left) {
      lines.push({ className: "is-note", text: t("Stopped for champion select: {count} left to refresh", { count: left }) });
    }
    if (lines.length) {
      overlay.classList.add("has-notes");
      const list = document.createElement("div");
      list.className = "rose-mod-import-messages" + (lines.length === 1 ? " is-single" : "");
      list.setAttribute("role", overlay.classList.contains("has-errors") ? "alert" : "status");
      lines.forEach((line) => {
        const row = document.createElement("div");
        row.className = line.className;
        row.textContent = line.text;
        list.appendChild(row);
      });
      card.appendChild(list);
    }
    if (overlay.classList.contains("has-errors")) {
      const close = document.createElement("button");
      close.type = "button";
      close.className = "rose-mod-import-close";
      close.textContent = t("Close");
      close.addEventListener("click", hideModsRefreshLoading);
      card.appendChild(close);
      close.focus();
      return;
    }
    // Done: a click anywhere closes it now, rather than going to the client behind
    overlay.addEventListener("click", hideModsRefreshLoading);
    modsRefreshTimer = setTimeout(hideModsRefreshLoading, lines.length ? MOD_IMPORT_NOTES_MS : MOD_IMPORT_DONE_MS);
  }

  function hideModsRefreshLoading() {
    clearTimeout(modsRefreshTimer);
    modsRefreshTimer = null;
    const overlay = document.getElementById("rose-mods-refresh-loading");
    if (overlay) overlay.remove();
  }

  // A match was found (or a champion select began): the loading must not
  // cover the client. The refresh goes on behind, and stops by itself in
  // champion select; the list of mods to refresh still shows it
  function handleModsRefreshPhase(payload) {
    const phase = String(payload?.phase || "");
    if (["ReadyCheck", "ChampSelect", "GameStart", "InProgress", "Reconnect"].includes(phase)) {
      const overlay = document.getElementById("rose-mods-refresh-loading");
      if (overlay && !overlay.classList.contains("is-done")) {
        modsRefreshOverlayHidden = true;
        hideModsRefreshLoading();
      }
    }
    requestModsRefreshState();
  }

  // The badge on Manage custom mods, its "Mods to refresh" entry, the rows of
  // the open manage lists and the refresh list, all from the same state
  function applyModsRefresh() {
    const count = (modsRefreshState.mods || []).length;
    const dropdown = document.getElementById("manage-custom-mods-dropdown");
    if (dropdown) {
      dropdown.classList.toggle("rose-has-refresh", count > 0);
      const option = dropdown.querySelector(".rose-refresh-option");
      if (option) option.textContent = t("Mods to refresh ({count})", { count });
    }
    const badge = document.getElementById("rose-manage-refresh-badge");
    if (badge) {
      badge.textContent = String(count);
      badge.style.display = count > 0 ? "block" : "none";
      badge.title = count === 1
        ? t("1 mod needs a refresh for this game version")
        : t("{count} mods need a refresh for this game version", { count });
    }
    applyErrorBadges();  // the count on the Rose icon
    syncRefreshMarkers();
    renderModsRefreshList();
  }

  // A manage row of a mod that needs a refresh: its tag and its Refresh button
  function addRefreshMarkers(row, nameWrapper, actions, mod) {
    const id = String(mod.relativePath || mod.id || "");
    if (!mod.needsRefresh || !id) return;
    row.dataset.refreshId = id;
    row.classList.add("needs-refresh");
    const tag = document.createElement("div");
    tag.className = "mod-refresh-tag";
    tag.textContent = t("Needs refresh");
    nameWrapper.appendChild(tag);
    const button = document.createElement("button");
    button.type = "button";
    button.className = "mod-refresh-button";
    button.textContent = t("Refresh");
    button.addEventListener("click", (e) => {
      e.stopPropagation();
      refreshMods([id]);
    });
    actions.prepend(button);
  }

  function syncRefreshMarkers() {
    const stale = staleModIds();
    const blocked = modsRefreshState.running || !modsRefreshState.allowed;
    document.querySelectorAll(".mod-manage-row[data-refresh-id]").forEach((row) => {
      const id = row.dataset.refreshId;
      const button = row.querySelector(".mod-refresh-button");
      if (!stale.has(id) && !modsRefreshing.has(id)) {
        // Refreshed: it is a mod like the others again
        row.classList.remove("needs-refresh");
        row.querySelector(".mod-refresh-tag")?.remove();
        button?.remove();
        delete row.dataset.refreshId;
        return;
      }
      if (button) {
        button.disabled = blocked;
        button.textContent = modsRefreshing.has(id) && modsRefreshState.running ? t("Refreshing...") : t("Refresh");
        button.title = modsRefreshState.allowed ? "" : t("Mods are refreshed outside champion select and games");
      }
    });
  }

  function openModsRefreshList() {
    createModsListDialog("mods-refresh-dialog", t("Mods to refresh"), null, null);
    renderModsRefreshList();
    requestModsRefreshState();
  }

  function renderModsRefreshList() {
    const listContainer = document.getElementById("mods-refresh-dialog-list");
    if (!listContainer) return;
    const mods = modsRefreshState.mods || [];
    const blocked = modsRefreshState.running || !modsRefreshState.allowed;
    listContainer.innerHTML = "";

    const banner = document.createElement("div");
    banner.className = "mods-refresh-banner";
    const text = document.createElement("div");
    text.className = "mods-refresh-banner-text";
    text.textContent = modsRefreshState.running && modsRefreshProgress
      ? modsRefreshProgress
      : !mods.length
        ? t("Every mod is ready for this game version")
        : mods.length === 1
          ? t("1 mod needs a refresh for this game version")
          : t("{count} mods need a refresh for this game version", { count: mods.length });
    banner.appendChild(text);
    if (mods.length) {
      const all = document.createElement("button");
      all.type = "button";
      all.className = "mod-refresh-button";
      all.textContent = t("Refresh all");
      all.disabled = blocked;
      all.addEventListener("click", () => refreshMods(null));
      banner.appendChild(all);
    }
    listContainer.appendChild(banner);
    if (!modsRefreshState.allowed && mods.length) {
      const note = document.createElement("div");
      note.className = "mods-refresh-note";
      note.textContent = t("Mods are refreshed outside champion select and games");
      listContainer.appendChild(note);
    }

    mods.forEach((mod) => {
      const row = document.createElement("div");
      row.className = "mod-manage-row needs-refresh";
      const info = document.createElement("div");
      info.className = "mod-manage-info";
      const name = document.createElement("div");
      name.className = "mod-manage-name";
      name.textContent = mod.name;
      info.appendChild(name);
      const category = MANAGE_MOD_CATEGORIES.find((c) => c.id === mod.category);
      const kind = document.createElement("div");
      kind.className = "mod-manage-kind";
      kind.textContent = t(category ? category.name : mod.category === "skins" ? "Skins" : "Others");
      info.appendChild(kind);
      row.appendChild(info);
      const actions = document.createElement("div");
      actions.className = "mod-manage-actions";
      const button = document.createElement("button");
      button.type = "button";
      button.className = "mod-refresh-button";
      const doing = modsRefreshState.running && modsRefreshing.has(String(mod.id));
      button.textContent = doing ? t("Refreshing...") : t("Refresh");
      button.disabled = blocked;
      button.addEventListener("click", () => refreshMods([mod.id]));
      actions.appendChild(button);
      row.appendChild(actions);
      listContainer.appendChild(row);
    });
  }

  function handleModsRefreshState(payload) {
    modsRefreshState = {
      mods: Array.isArray(payload?.mods) ? payload.mods : [],
      running: Boolean(payload?.running),
      allowed: payload?.allowed !== false,
    };
    if (!modsRefreshState.running) {
      modsRefreshProgress = "";
      modsRefreshing = new Set();
      modsRefreshOverlayHidden = false;
      // No refresh runs: a loading still turning lost its answer (Rose restarted)
      const overlay = document.getElementById("rose-mods-refresh-loading");
      if (overlay && !overlay.classList.contains("is-done")) hideModsRefreshLoading();
    } else if (payload?.progress) {
      showModsRefreshLoading(payload.progress);  // a refresh already running when the client loaded
    }
    applyModsRefresh();
  }

  function handleModsRefreshProgress(payload) {
    modsRefreshState = { ...modsRefreshState, running: true };
    modsRefreshProgress = t("Refreshing {name} ({done}/{total})...", {
      name: payload?.name || "", done: (payload?.done || 0) + 1, total: payload?.total || 1,
    });
    showModsRefreshLoading(payload);
    applyModsRefresh();
  }

  function handleModsRefreshResult(payload) {
    modsRefreshProgress = "";
    modsRefreshState = { ...modsRefreshState, running: false };
    modsRefreshOverlayHidden = false;
    showModsRefreshDone(payload);
    requestModsRefreshState();
  }

  // -- Patch notes: the notes of this version's GitHub release, or of the
  // latest one while this version has none, which Rose reads (and keeps for
  // a day). Shown as text: nothing of them is run as HTML

  function openReleaseNotes() {
    const { listContainer } = createModsListDialog("rose-release-notes-dialog", t("Patch notes"), null, null);
    listContainer.innerHTML = `<div class="rose-manage-empty">${escapeHtml(t("Loading patch notes..."))}</div>`;
    if (bridge) bridge.send({ type: "request-release-notes" });
  }

  // A line of the notes without its Markdown marks
  function plainNotesText(text) {
    return String(text)
      .replace(/\[([^\]]+)\]\([^)]*\)/g, "$1")
      .replace(/(\*\*|__|`)/g, "")
      .trim();
  }

  function renderReleaseNotes(payload) {
    const listContainer = document.getElementById("rose-release-notes-dialog-list");
    if (!listContainer) return;
    listContainer.innerHTML = "";
    const body = String(payload?.body || "").replace(/\r/g, "").trim();
    if (!body) {
      const empty = document.createElement("div");
      empty.className = "rose-manage-empty";
      empty.textContent = t("Could not load the patch notes");
      listContainer.appendChild(empty);
      return;
    }

    const head = document.createElement("div");
    head.className = "rose-notes-head";
    head.textContent = `Rose v${String(payload.version || "").replace(/^v/i, "")}`;
    listContainer.appendChild(head);
    const published = payload.publishedAt ? new Date(payload.publishedAt) : null;
    if (published && !Number.isNaN(published.getTime())) {
      const date = document.createElement("div");
      date.className = "rose-notes-date";
      date.textContent = published.toLocaleDateString(undefined, { year: "numeric", month: "long", day: "numeric" });
      listContainer.appendChild(date);
    }

    const text = document.createElement("div");
    text.className = "rose-notes-body";
    // (a first line that only repeats the title above is left out)
    const lines = body.split("\n").filter((line, index) => index > 0 || !/^\s*#*\s*Rose\s+v?[\d.]+\s*$/i.test(line));
    const isBullet = (line) => /^\s*[-*\u2022]\s+/.test(line || "");
    lines.forEach((line, index) => {
      const row = document.createElement("div");
      const heading = /^\s*#{1,6}\s+(.*)$/.exec(line);
      const next = lines.slice(index + 1).find((later) => later.trim());
      if (!line.trim()) {
        if (!text.firstChild) return;  // no gap above the first line
        row.className = "rose-notes-gap";
      } else if (heading) {
        row.className = "rose-notes-heading";
        row.textContent = plainNotesText(heading[1]);
      } else if (isBullet(line)) {
        row.className = "rose-notes-bullet";
        row.style.marginLeft = `${Math.min(3, Math.floor(/^\s*/.exec(line)[0].length / 2)) * 12}px`;
        row.textContent = plainNotesText(line.replace(/^\s*[-*\u2022]\s+/, ""));
      } else if (isBullet(next) && line.trim().length <= 60 && !/[.!?]$/.test(line.trim())) {
        // A short line above a list is its title ("Highlights", "Fixes")
        row.className = "rose-notes-heading";
        row.textContent = plainNotesText(line.replace(/:$/, ""));
      } else {
        row.textContent = plainNotesText(line);
      }
      text.appendChild(row);
    });
    listContainer.appendChild(text);
  }

  // Manage Mods only offers the categories Rose says have a mod added (null until it answers)
  let categoriesWithMods = null;

  function requestManageCategories() {
    if (bridge && document.getElementById("manage-custom-mods-dropdown")) {
      bridge.send({ type: "request-manage-categories" });
    }
    requestModsRefreshState();  // a mod added, deleted or renamed changes it too
  }

  function handleManageCategoriesResponse(payload) {
    categoriesWithMods = Array.isArray(payload.categories) ? payload.categories : [];
    applyManageCategories();
  }

  function applyManageCategories(dropdown = document.getElementById("manage-custom-mods-dropdown")) {
    if (!dropdown) return;
    const categories = categoriesWithMods || [];
    dropdown.querySelectorAll('lol-uikit-dropdown-option:not([value=""]):not([value="refresh"])').forEach((option) => {
      option.classList.toggle("rose-empty-category", !categories.includes(option.getAttribute("value")));
    });
    // Before Rose answers nothing is offered, but "no mods" isn't claimed yet either
    dropdown.classList.toggle("rose-no-mods", categoriesWithMods !== null && categories.length === 0);
  }

  function handleManageCategorySelection(category) {
    if (category === "refresh") {
      openModsRefreshList();
    } else if (category === "skins") {
      openChampionSelection("manage");
    } else {
      openCategoryModsList(category);
    }
  }

  function createModsListDialog(id, titleText, onBack, onDismiss) {
    const existingDialog = document.getElementById(id);
    if (existingDialog) {
      existingDialog.remove();
    }

    const dismiss = () => {
      dialog.remove();
      if (onDismiss) onDismiss();
    };

    const dialog = document.createElement("div");
    dialog.id = id;
    dialog.style.cssText = "position:fixed;top:0;left:0;width:100%;height:100%;z-index:10001;background:rgba(0,0,0,0.5);display:flex;align-items:center;justify-content:center;";
    dialog.addEventListener("click", (e) => {
      if (e.target === dialog) {
        dismiss();
      }
    });
    document.body.appendChild(dialog);

    const flyoutFrame = document.createElement("div");
    flyoutFrame.className = "flyout";
    flyoutFrame.style.maxHeight = "75vh";
    flyoutFrame.style.width = "700px";
    flyoutFrame.style.boxSizing = "border-box";
    flyoutFrame.style.overflowY = "hidden";
    flyoutFrame.style.overflowX = "hidden";
    flyoutFrame.style.position = "relative";
    flyoutFrame.style.zIndex = "10002";
    flyoutFrame.addEventListener("click", (e) => e.stopPropagation());

    const flyoutContent = document.createElement("div");
    flyoutContent.className = "lc-flyout-content rose-manage-dialog";
    flyoutContent.style.cssText = "display:flex;flex-direction:column;box-sizing:border-box;background:#010a13;border:1px solid #c8aa6e;padding:20px;width:100%;box-shadow:0 4px 12px rgba(0,0,0,0.5);color:#cdbe91;font-family:'Beaufort for LOL',serif;";

    const header = document.createElement("div");
    header.className = "dialog-header";

    const backButton = document.createElement("button");
    backButton.className = "back-button";
    backButton.innerHTML = '<svg viewBox="0 0 24 24"><polyline points="15 18 9 12 15 6"></polyline></svg>';
    backButton.setAttribute("aria-label", t("Go back"));
    backButton.addEventListener("click", (e) => {
      e.stopPropagation();
      dismiss();
      if (onBack) onBack();
    });
    header.appendChild(backButton);

    const titleWrapper = document.createElement("div");
    titleWrapper.className = "dialog-title-wrapper";
    titleWrapper.textContent = titleText;
    header.appendChild(titleWrapper);
    flyoutContent.appendChild(header);

    const listContainer = document.createElement("div");
    listContainer.id = `${id}-list`;
    listContainer.className = "rose-manage-list";
    listContainer.innerHTML = `<div class="rose-manage-empty">${escapeHtml(t("Loading mods..."))}</div>`;
    flyoutContent.appendChild(listContainer);

    flyoutFrame.appendChild(flyoutContent);
    dialog.appendChild(flyoutFrame);
    return { dialog, listContainer };
  }

  function renderModRow(listContainer, mod, onDelete, onRename, onImage, onSelect) {
    const row = document.createElement("div");
    row.className = "mod-manage-row";

    const infoWrapper = document.createElement("div");
    infoWrapper.className = "mod-manage-info";

    if (onSelect) {
      const selection = document.createElement("input");
      selection.type = "checkbox";
      selection.checked = Boolean(mod.selected);
      selection.setAttribute("aria-label", t("Select mod {name}", { name: mod.displayName || mod.name }));
      selection.dataset.modSelection = "true";
      selection.className = "mod-manage-check";
      selection.addEventListener("change", () => onSelect(selection.checked));
      infoWrapper.appendChild(selection);
    }

    if (mod.thumbnailUrl) {
      const thumb = document.createElement("img");
      thumb.src = mod.thumbnailUrl;
      thumb.alt = mod.name;
      thumb.className = "mod-manage-thumb";
      thumb.onerror = function () { this.style.display = "none"; };
      infoWrapper.appendChild(thumb);
    }

    // The name, and under it what the user must know of the mod
    const displayLabel = mod.displayName || mod.name;
    const nameWrapper = document.createElement("div");
    nameWrapper.className = "mod-manage-text";
    const nameEl = document.createElement("div");
    nameEl.className = "mod-manage-name";
    nameEl.textContent = displayLabel;
    nameEl.title = displayLabel;
    nameWrapper.appendChild(nameEl);
    infoWrapper.appendChild(nameWrapper);

    if (mod.missing) {
      row.classList.add("is-missing");
      const missingEl = document.createElement("div");
      missingEl.className = "mod-manage-kind";
      missingEl.textContent = t("Missing - add it again");
      nameWrapper.appendChild(missingEl);
    }

    row.appendChild(infoWrapper);

    const actions = document.createElement("div");
    actions.className = "mod-manage-actions";

    if (onRename) {
      const renameButton = document.createElement("button");
      renameButton.type = "button";
      renameButton.className = "mod-rename-button";
      renameButton.textContent = t("Rename");
      renameButton.addEventListener("click", (e) => {
        e.stopPropagation();
        promptRenameMod(displayLabel, (newName) => onRename(renameButton, row, newName));
      });
      actions.appendChild(renameButton);
    }

    if (onImage && mod.imageEditable) {
      const imageButton = document.createElement("button");
      imageButton.type = "button";
      imageButton.className = "mod-rename-button";
      imageButton.textContent = t(mod.thumbnailUrl ? "Change image" : "Add image");
      imageButton.addEventListener("click", (e) => {
        e.stopPropagation();
        onImage(imageButton, row);
      });
      actions.appendChild(imageButton);
    }

    const deleteButton = document.createElement("button");
    deleteButton.type = "button";
    deleteButton.className = "mod-delete-button";
    deleteButton.textContent = t("Delete");
    deleteButton.addEventListener("click", (e) => {
      e.stopPropagation();
      confirmDeleteMod(displayLabel, () => onDelete(deleteButton, row));
    });
    actions.appendChild(deleteButton);
    addRefreshMarkers(row, nameWrapper, actions, mod);

    row.appendChild(actions);
    listContainer.appendChild(row);
  }

  function renderModSelectionToolbar(listContainer, mods, selection, keyForMod, onDeleteSelected) {
    const toolbar = document.createElement("div");
    toolbar.className = "mod-manage-toolbar";

    const selectAllLabel = document.createElement("label");
    selectAllLabel.className = "mod-manage-select-all";
    const selectAll = document.createElement("input");
    selectAll.type = "checkbox";
    selectAll.setAttribute("aria-label", t("Select all mods"));
    selectAllLabel.appendChild(selectAll);
    const selectAllText = document.createElement("span");
    selectAllText.textContent = t("Select all");
    selectAllLabel.appendChild(selectAllText);
    toolbar.appendChild(selectAllLabel);

    const deleteSelected = document.createElement("button");
    deleteSelected.type = "button";
    deleteSelected.className = "mod-delete-button";
    toolbar.appendChild(deleteSelected);

    const updateSelection = () => {
      const checkboxes = Array.from(listContainer.querySelectorAll("input[data-mod-selection]"));
      checkboxes.forEach((checkbox, index) => {
        checkbox.checked = selection.has(keyForMod(mods[index]));
      });
      deleteSelected.disabled = selection.size === 0;
      deleteSelected.textContent = t("Delete selected ({count})", { count: selection.size });
      const selectedCount = mods.filter((mod) => selection.has(keyForMod(mod))).length;
      selectAll.checked = mods.length > 0 && selectedCount === mods.length;
      selectAll.indeterminate = selectedCount > 0 && selectedCount < mods.length;
    };

    selectAll.addEventListener("change", () => {
      if (selectAll.checked) {
        mods.forEach((mod) => selection.set(keyForMod(mod), mod));
      } else {
        mods.forEach((mod) => selection.delete(keyForMod(mod)));
      }
      updateSelection();
    });

    deleteSelected.addEventListener("click", () => {
      const selectedMods = Array.from(selection.values());
      if (!selectedMods.length) return;
      confirmDeleteMod(null, () => onDeleteSelected(selectedMods, toolbar), selectedMods.length);
    });

    listContainer.prepend(toolbar);
    return updateSelection;
  }

  function promptRenameMod(currentName, onConfirm) {
    const existing = document.getElementById("rename-mod-dialog");
    if (existing) existing.remove();

    const dlg = document.createElement("div");
    dlg.id = "rename-mod-dialog";
    dlg.style.cssText = "position:fixed;top:0;left:0;width:100%;height:100%;z-index:10004;";

    const backdrop = document.createElement("div");
    backdrop.className = "backdrop";
    backdrop.addEventListener("click", () => dlg.remove());
    dlg.appendChild(backdrop);

    const box = document.createElement("div");
    box.className = "flyout";
    box.style.cssText = "position:absolute;top:50%;left:50%;transform:translate(-50%,-50%);width:380px;padding:20px;background:#010a13;border:1px solid #c8aa6e;box-sizing:border-box;";
    box.addEventListener("click", (e) => e.stopPropagation());

    const label = document.createElement("div");
    label.textContent = t("Rename mod");
    label.style.cssText = "color:#c8aa6e;font-family:'Beaufort for LOL',serif;font-size:16px;font-weight:bold;margin-bottom:12px;text-align:center;";
    box.appendChild(label);

    const input = document.createElement("input");
    input.type = "text";
    input.value = currentName || "";
    input.maxLength = 100;
    input.style.cssText = "width:100%;padding:8px;background:#1e2328;border:1px solid #5c5b56;color:#cdbe91;font-size:14px;font-family:'Beaufort for LOL',serif;box-sizing:border-box;outline:none;";
    box.appendChild(input);

    const actionsRow = document.createElement("div");
    actionsRow.style.cssText = "display:flex;justify-content:flex-end;gap:10px;margin-top:16px;";

    const saveButton = document.createElement("button");
    saveButton.type = "button";
    saveButton.className = "mod-save-button";
    saveButton.textContent = t("Save");
    const submit = () => {
      const value = input.value.trim();
      if (!value) return;
      dlg.remove();
      onConfirm(value);
    };
    saveButton.addEventListener("click", submit);
    actionsRow.appendChild(saveButton);

    const cancelButton = document.createElement("button");
    cancelButton.type = "button";
    cancelButton.className = "mod-rename-button";
    cancelButton.textContent = t("Cancel");
    cancelButton.addEventListener("click", () => dlg.remove());
    actionsRow.appendChild(cancelButton);

    box.appendChild(actionsRow);
    dlg.appendChild(box);
    document.body.appendChild(dlg);

    input.focus();
    input.select();
    input.addEventListener("keydown", (e) => {
      if (e.key === "Enter") { e.preventDefault(); submit(); }
      else if (e.key === "Escape") { e.preventDefault(); dlg.remove(); }
    });
  }

  function confirmDeleteMod(modName, onConfirm, selectedCount = 0) {
    const existing = document.getElementById("delete-mod-confirm-dialog");
    if (existing) existing.remove();

    const confirmDialog = document.createElement("div");
    confirmDialog.id = "delete-mod-confirm-dialog";
    confirmDialog.style.cssText = "position:fixed;top:0;left:0;width:100%;height:100%;z-index:10004;";

    const backdrop = document.createElement("div");
    backdrop.className = "backdrop";
    backdrop.style.cssText = "position:absolute;inset:0;background:rgba(0,0,0,0.55);";
    backdrop.addEventListener("click", () => confirmDialog.remove());
    confirmDialog.appendChild(backdrop);

    const box = document.createElement("div");
    box.className = "flyout";
    box.style.cssText = "position:absolute;top:50%;left:50%;transform:translate(-50%,-50%);width:360px;padding:20px;background:#010a13;border:1px solid #c8aa6e;box-sizing:border-box;box-shadow:0 4px 12px rgba(0,0,0,0.5);";
    box.addEventListener("click", (e) => e.stopPropagation());

    const message = document.createElement("div");
    message.style.color = "#cdbe91";
    message.style.fontFamily = '"Beaufort for LOL", serif';
    message.style.marginBottom = "16px";
    message.textContent = selectedCount > 0
      ? selectedCount === 1
        ? t("Delete the selected mod? This cannot be undone.")
        : t("Delete {count} selected mods? This cannot be undone.", { count: selectedCount })
      : t('Delete mod "{name}"? This cannot be undone.', { name: modName });
    box.appendChild(message);

    const actions = document.createElement("div");
    actions.style.display = "flex";
    actions.style.justifyContent = "flex-end";
    actions.style.gap = "10px";

    const cancelButton = document.createElement("button");
    cancelButton.type = "button";
    cancelButton.className = "mod-rename-button";
    cancelButton.textContent = t("Cancel");
    cancelButton.addEventListener("click", () => confirmDialog.remove());
    actions.appendChild(cancelButton);

    const deleteButton = document.createElement("button");
    deleteButton.type = "button";
    deleteButton.className = "mod-delete-button";
    deleteButton.textContent = t("Delete");
    deleteButton.addEventListener("click", () => {
      confirmDialog.remove();
      onConfirm();
    });
    actions.appendChild(deleteButton);

    box.appendChild(actions);
    confirmDialog.appendChild(box);
    document.body.appendChild(confirmDialog);
  }

  function openChampionModsList(championId) {
    createModsListDialog(
      "champion-mods-manage-dialog",
      t("Manage Mods - Loading..."),
      () => openChampionSelection("manage"),
      () => {
        delete window.__roseManageChampionId;
        delete window.__roseManageChampionSelectedMods;
      }
    );
    window.__roseManageChampionId = championId;
    window.__roseManageChampionSelectedMods = new Map();

    if (bridge) bridge.send({
      type: "request-manage-champion-mods",
      championId: championId,
    });
  }

  function closeChampionModsList() {
    const dialog = document.getElementById("champion-mods-manage-dialog");
    if (dialog) dialog.remove();
    delete window.__roseManageChampionId;
    delete window.__roseManageChampionSelectedMods;
  }

  function handleManageSkinModsResponse(payload) {
    if (Number(payload.championId) !== Number(window.__roseManageChampionId)) return;

    const dialog = document.getElementById("champion-mods-manage-dialog");
    const listContainer = document.getElementById("champion-mods-manage-dialog-list");
    if (!dialog || !listContainer) return;

    const titleWrapper = dialog.querySelector(".dialog-title-wrapper");
    if (titleWrapper) {
      titleWrapper.textContent = payload.championName
        ? t("Manage Mods - {name}", { name: payload.championName })
        : t("Manage Mods");
    }

    listContainer.innerHTML = "";
    const mods = payload.mods || [];
    if (mods.length === 0) {
      listContainer.innerHTML = `<div class="rose-manage-empty">${escapeHtml(t("No custom mods installed for this champion."))}</div>`;
      return;
    }

    // De-duplicate by path: the same folder can appear once per target skin.
    const seen = new Set();
    const uniqueMods = mods.filter((mod) => {
      const key = mod.relativePath || mod.modName;
      if (seen.has(key)) return false;
      seen.add(key);
      return true;
    });
    const selection = window.__roseManageChampionSelectedMods || new Map();
    const currentKeys = new Set(uniqueMods.map((mod) => mod.relativePath || mod.modName));
    Array.from(selection.keys()).forEach((key) => {
      if (!currentKeys.has(key)) selection.delete(key);
    });
    const updateSelection = renderModSelectionToolbar(
      listContainer,
      uniqueMods,
      selection,
      (mod) => mod.relativePath || mod.modName,
      (selectedMods, toolbar) => {
        if (!bridge) return;
        toolbar.querySelectorAll("button, input").forEach((control) => { control.disabled = true; });
        listContainer.querySelectorAll("button, input").forEach((control) => { control.disabled = true; });
        bridge.send({
          type: "delete-champion-mods",
          championId: window.__roseManageChampionId,
          mods: selectedMods.map((mod) => ({
            modName: mod.modName,
            relativePath: mod.relativePath,
          })),
        });
      }
    );
    uniqueMods.forEach((mod) => {
      const key = mod.relativePath || mod.modName;
      renderModRow(
        listContainer,
        {
          name: mod.modName,
          displayName: mod.displayName,
          thumbnailUrl: mod.thumbnailUrl,
          imageEditable: mod.imageEditable,
          selected: selection.has(key),
        },
        (deleteButton, row) => {
          deleteButton.disabled = true;
          deleteButton.textContent = t("Deleting...");
          if (bridge) bridge.send({
            type: "delete-champion-mod",
            championId: window.__roseManageChampionId,
            modName: mod.modName,
            relativePath: mod.relativePath,
          });
        },
        (renameButton, row, newName) => {
          renameButton.disabled = true;
          renameButton.textContent = t("Saving...");
          if (bridge) bridge.send({
            type: "rename-champion-mod",
            championId: window.__roseManageChampionId,
            modName: mod.modName,
            relativePath: mod.relativePath,
            newName: newName,
          });
        },
        (imageButton) => {
          imageButton.disabled = true;
          imageButton.textContent = t("Saving...");
          if (bridge) bridge.send({
            type: "set-champion-mod-image",
            championId: window.__roseManageChampionId,
            relativePath: mod.relativePath,
          });
        },
        (selected) => {
          if (selected) selection.set(key, mod);
          else selection.delete(key);
          updateSelection();
        }
      );
    });
    updateSelection();
  }

  function handleChampionModsBulkDeleted(payload) {
    const results = payload.results || [];
    results.filter((result) => !result.success).forEach((result) => {
      log("error", `Failed to delete champion mod ${result.modName || ""}: ${result.error || "unknown error"}`);
    });
    if (payload.error) log("error", `Failed to delete selected champion mods: ${payload.error}`);
    if (payload.deletedCount > 0) {
      log("info", `Deleted ${payload.deletedCount} champion mod(s)`);
      requestManageCategories();
    }
    if (
      document.getElementById("champion-mods-manage-dialog") &&
      Number(payload.championId) === Number(window.__roseManageChampionId)
    ) {
      openChampionModsList(payload.championId);
    }
  }

  function handleChampionModImageUpdated(payload) {
    if (!payload.success) {
      if (!payload.cancelled) {
        log("error", "Failed to update skin mod image: " + (payload.error || "unknown error"));
      }
    } else {
      log("info", `Skin mod image updated: ${payload.relativePath}`);
      requestManageCategories();
    }
    if (
      document.getElementById("champion-mods-manage-dialog") &&
      Number(payload.championId) === Number(window.__roseManageChampionId) &&
      bridge
    ) {
      bridge.send({
        type: "request-manage-champion-mods",
        championId: payload.championId,
      });
    }
  }

  function handleChampionModDeleted(payload) {
    if (!payload.success) {
      log("error", "Failed to delete champion mod: " + (payload.error || "unknown error"));
    } else {
      log("info", `Champion mod deleted: champion=${payload.championId}, mod=${payload.modName}`);
      requestManageCategories();
    }
    if (
      document.getElementById("champion-mods-manage-dialog") &&
      Number(payload.championId) === Number(window.__roseManageChampionId)
    ) {
      openChampionModsList(payload.championId);
    }
  }

  function handleChampionModRenamed(payload) {
    if (!payload.success) {
      log("error", "Failed to rename champion mod: " + (payload.error || "unknown error"));
    } else {
      log("info", `Champion mod renamed: champion=${payload.championId}, mod=${payload.modName} -> ${payload.displayName}`);
    }
    if (
      document.getElementById("champion-mods-manage-dialog") &&
      Number(payload.championId) === Number(window.__roseManageChampionId)
    ) {
      openChampionModsList(payload.championId);
    }
  }

  function openCategoryModsList(category) {
    const categoryMeta = MANAGE_MOD_CATEGORIES.find((c) => c.id === category);
    createModsListDialog(
      "category-mods-manage-dialog",
      t("Manage Mods - {name}", { name: categoryMeta ? t(categoryMeta.name) : category }),
      null,
      () => {
        delete window.__roseManageCategory;
        delete window.__roseManageCategorySelectedMods;
      }
    );
    window.__roseManageCategory = category;
    window.__roseManageCategorySelectedMods = new Map();

    if (bridge) bridge.send({
      type: "request-manage-category-mods",
      category: category,
    });
  }

  function handleManageCategoryModsResponse(payload) {
    if (payload.category !== window.__roseManageCategory) return;

    const listContainer = document.getElementById("category-mods-manage-dialog-list");
    if (!listContainer) return;

    listContainer.innerHTML = "";
    const mods = payload.mods || [];
    if (mods.length === 0) {
      listContainer.innerHTML = `<div class="rose-manage-empty">${escapeHtml(t("No custom mods installed in this category."))}</div>`;
      return;
    }

    const selection = window.__roseManageCategorySelectedMods || new Map();
    const currentKeys = new Set(mods.map((mod) => mod.name));
    Array.from(selection.keys()).forEach((key) => {
      if (!currentKeys.has(key)) selection.delete(key);
    });
    const updateSelection = renderModSelectionToolbar(
      listContainer,
      mods,
      selection,
      (mod) => mod.name,
      (selectedMods, toolbar) => {
        if (!bridge) return;
        toolbar.querySelectorAll("button, input").forEach((control) => { control.disabled = true; });
        listContainer.querySelectorAll("button, input").forEach((control) => { control.disabled = true; });
        bridge.send({
          type: "delete-category-mods",
          category: window.__roseManageCategory,
          mods: selectedMods.map((mod) => ({ modName: mod.name })),
        });
      }
    );
    mods.forEach((mod) => {
      const key = mod.name;
      renderModRow(
        listContainer,
        { name: mod.name, displayName: mod.displayName, missing: mod.missing, selected: selection.has(key) },
        (deleteButton) => {
          deleteButton.disabled = true;
          deleteButton.textContent = t("Deleting...");
          if (bridge) bridge.send({
            type: "delete-category-mod",
            category: window.__roseManageCategory,
            modName: mod.name,
          });
        },
        (renameButton, row, newName) => {
          renameButton.disabled = true;
          renameButton.textContent = t("Saving...");
          if (bridge) bridge.send({
            type: "rename-category-mod",
            category: window.__roseManageCategory,
            modName: mod.name,
            newName: newName,
          });
        },
        null, // category mods have no image
        (selected) => {
          if (selected) selection.set(key, mod);
          else selection.delete(key);
          updateSelection();
        }
      );
    });
    updateSelection();
  }

  function handleCategoryModsBulkDeleted(payload) {
    const results = payload.results || [];
    results.filter((result) => !result.success).forEach((result) => {
      log("error", `Failed to delete category mod ${result.modName || ""}: ${result.error || "unknown error"}`);
    });
    if (payload.error) log("error", `Failed to delete selected category mods: ${payload.error}`);
    if (payload.deletedCount > 0) {
      log("info", `Deleted ${payload.deletedCount} mod(s) from ${payload.category}`);
      requestManageCategories();
    }
    if (
      document.getElementById("category-mods-manage-dialog") &&
      payload.category === window.__roseManageCategory
    ) {
      openCategoryModsList(payload.category);
    }
  }

  function handleCategoryModDeleted(payload) {
    if (!payload.success) {
      log("error", "Failed to delete category mod: " + (payload.error || "unknown error"));
    } else {
      log("info", `Category mod deleted: category=${payload.category}, mod=${payload.modName}`);
      requestManageCategories();
    }
    if (
      document.getElementById("category-mods-manage-dialog") &&
      payload.category === window.__roseManageCategory
    ) {
      openCategoryModsList(payload.category);
    }
  }

  function handleCategoryModRenamed(payload) {
    if (!payload.success) {
      log("error", "Failed to rename category mod: " + (payload.error || "unknown error"));
    } else {
      log("info", `Category mod renamed: category=${payload.category}, mod=${payload.modName} -> ${payload.displayName}`);
    }
    if (
      document.getElementById("category-mods-manage-dialog") &&
      payload.category === window.__roseManageCategory
    ) {
      openCategoryModsList(payload.category);
    }
  }

  function handleChampionsListResponse(payload) {
    const loadingIndicator = document.getElementById("champion-loading");
    if (loadingIndicator) {
      loadingIndicator.style.display = "none";
    }

    const championsGrid = document.getElementById("champions-grid");
    if (!championsGrid) return;

    if (payload.error) {
      championsGrid.innerHTML = `<div style="grid-column: 1 / -1; color: #ff6b6b; text-align: center; padding: 20px; font-family: 'Beaufort for LOL', serif;">${escapeHtml(tAny(payload.error))}</div>`;
      return;
    }

    const champions = payload.champions || [];
    if (champions.length === 0) {
      const emptyText = window.__roseChampionSelectionMode === "manage"
        ? t("No champions have custom skins yet.")
        : t("No champions found. Please ensure League of Legends client is running.");
      championsGrid.innerHTML = `<div style="grid-column: 1 / -1; color: #cdbe91; text-align: center; padding: 20px; font-family: 'Beaufort for LOL', serif;">${escapeHtml(emptyText)}</div>`;
      return;
    }

    // Store champions for search functionality
    window.__roseAllChampions = champions;

    // Render champions
    if (window.__roseChampionRenderer) {
      window.__roseChampionRenderer(champions);
    } else {
      // Fallback: render directly
      renderChampionsGrid(champions);
    }
  }

  function handleChampionSkinsResponse(payload) {
    const loadingIndicator = document.getElementById("skin-loading");
    if (loadingIndicator) {
      loadingIndicator.style.display = "none";
    }

    const skinsList = document.getElementById("skins-list");
    if (!skinsList) return;

    if (payload.error) {
      let skinsListContainer = skinsList.querySelector(".skins-list-container");
      if (!skinsListContainer) {
        skinsListContainer = document.createElement("div");
        skinsListContainer.className = "skins-list-container";
        skinsList.innerHTML = "";
        skinsList.appendChild(skinsListContainer);
      } else {
        skinsListContainer.innerHTML = "";
      }
      skinsListContainer.innerHTML = `<div style="color: #ff6b6b; text-align: center; padding: 20px; font-family: 'Beaufort for LOL', serif;">${escapeHtml(tAny(payload.error))}</div>`;
      return;
    }

    const skins = payload.skins || [];
    const championId = payload.championId;

    // Update title with champion name if available
    const header = document.getElementById("skin-selection-header");
    if (header && payload.championName) {
      const titleWrapper = header.querySelector(".dialog-title-wrapper");
      if (titleWrapper) {
        titleWrapper.textContent = t("Select Skins & Chromas - {name}", { name: payload.championName });
      }
    }

    // Get or create the container inside the scrollable
    let skinsListContainer = skinsList.querySelector(".skins-list-container");
    if (!skinsListContainer) {
      skinsListContainer = document.createElement("div");
      skinsListContainer.className = "skins-list-container";
      skinsList.innerHTML = "";
      skinsList.appendChild(skinsListContainer);
    } else {
      skinsListContainer.innerHTML = "";
    }

    if (skins.length === 0) {
      skinsListContainer.innerHTML = `<div class="rose-manage-empty">${escapeHtml(t("No skins found for this champion."))}</div>`;
      return;
    }

    const baseSkins = skins.filter((skin) => !skin.isChroma);
    const chromasByBaseSkin = new Map();
    skins.filter((skin) => skin.isChroma).forEach((chroma) => {
      const baseSkinId = Number(chroma.baseSkinId);
      if (!Number.isFinite(baseSkinId)) return;
      if (!chromasByBaseSkin.has(baseSkinId)) {
        chromasByBaseSkin.set(baseSkinId, []);
      }
      chromasByBaseSkin.get(baseSkinId).push(chroma);
    });

    const getSkinId = (skin) => Number(skin.skinId || skin.id);
    const getTilePath = (skin) => {
      const skinId = getSkinId(skin);
      return skin.tilePath || `/lol-game-data/assets/v1/champion-tiles/${skinId}.jpg`;
    };

    baseSkins.forEach((skin) => {
      const baseSkinId = getSkinId(skin);
      const chromas = chromasByBaseSkin.get(baseSkinId) || [];
      const card = document.createElement("div");
      card.className = "skin-card";
      card.dataset.baseSkinId = String(baseSkinId);

      const inner = document.createElement("div");
      inner.className = "skin-card-inner";

      const front = document.createElement("div");
      front.className = "skin-card-face skin-card-front";
      front.dataset.targetSkinId = String(baseSkinId);
      front.setAttribute("role", "button");
      front.setAttribute("aria-pressed", "false");

      const img = document.createElement("img");
      img.src = getTilePath(skin);
      img.alt = skin.name || t("Skin {id}", { id: baseSkinId });
      img.loading = "lazy";
      img.onerror = function () { this.style.display = "none"; };
      front.appendChild(img);

      const nameEl = document.createElement("div");
      nameEl.className = "skin-name";
      nameEl.textContent = skin.name || t("Skin {id}", { id: baseSkinId });
      front.appendChild(nameEl);

      front.addEventListener("click", () => handleSkinSelection(championId, baseSkinId));

      if (chromas.length > 0) {
        const chromaButton = document.createElement("button");
        chromaButton.type = "button";
        chromaButton.className = "skin-chroma-button";
        chromaButton.textContent = t("Chromas {count}", { count: chromas.length });
        chromaButton.setAttribute("aria-label", t("Show {count} chromas", { count: chromas.length }));
        chromaButton.addEventListener("click", (event) => {
          event.preventDefault();
          event.stopPropagation();
          card.classList.add("is-flipped");
        });
        front.appendChild(chromaButton);
      }
      inner.appendChild(front);

      if (chromas.length > 0) {
        const back = document.createElement("div");
        back.className = "skin-card-face skin-card-back";

        const backHeader = document.createElement("div");
        backHeader.className = "skin-card-back-header";

        const backButton = document.createElement("button");
        backButton.type = "button";
        backButton.className = "skin-card-back-close";
        backButton.textContent = "\u2039";
        backButton.setAttribute("aria-label", t("Back to skin"));
        backButton.addEventListener("click", (event) => {
          event.preventDefault();
          event.stopPropagation();
          card.classList.remove("is-flipped");
        });
        backHeader.appendChild(backButton);

        const backTitle = document.createElement("span");
        backTitle.textContent = t("{name} - Chromas", { name: skin.name || t("Skin") });
        backHeader.appendChild(backTitle);
        back.appendChild(backHeader);

        const options = document.createElement("div");
        options.className = "skin-card-back-options";
        [skin, ...chromas].forEach((optionSkin, optionIndex) => {
          const optionId = getSkinId(optionSkin);
          const option = document.createElement("button");
          option.type = "button";
          option.className = "skin-option";
          option.dataset.targetSkinId = String(optionId);
          option.setAttribute("aria-pressed", "false");

          const optionImg = document.createElement("img");
          optionImg.src = getTilePath(optionSkin);
          optionImg.alt = optionSkin.name || t("Skin {id}", { id: optionId });
          optionImg.loading = "lazy";
          optionImg.onerror = function () { this.style.display = "none"; };
          option.appendChild(optionImg);

          const optionName = document.createElement("span");
          optionName.className = "skin-option-name";
          optionName.textContent = optionIndex === 0
            ? t("Base skin")
            : (optionSkin.name || t("Chroma {id}", { id: optionId }));
          option.appendChild(optionName);

          option.addEventListener("click", (event) => {
            event.preventDefault();
            event.stopPropagation();
            handleSkinSelection(championId, optionId);
          });
          options.appendChild(option);
        });
        back.appendChild(options);
        inner.appendChild(back);
      }

      card.appendChild(inner);
      skinsListContainer.appendChild(card);
    });
    updateSkinSelectionUI();
  }

  // A small mod imports almost instantly: the spinner stays at least this long first
  const MOD_IMPORT_MIN_LOADING_MS = 700;
  // Matches the is-done fade out (1.25s delay + 0.25s)
  const MOD_IMPORT_DONE_MS = 1500;
  // With a note to read: matches its later fade (4.6s delay + 0.4s)
  const MOD_IMPORT_NOTES_MS = 5000;
  let modImportShownAt = 0;
  let modImportTimer = null;

  // Rose sends mod-import-started once a file is picked and folder-opened-response
  // when the import is over. It can't be dismissed: only the answer or losing Rose ends it
  function showModImportLoading(payload) {
    hideModImportLoading();
    modImportShownAt = Date.now();

    const overlay = document.createElement("div");
    overlay.id = "rose-mod-import-loading";

    const card = document.createElement("div");
    card.className = "rose-mod-import-card";
    card.setAttribute("role", "status");

    const spinner = document.createElement("div");
    spinner.className = "rose-mod-import-spinner";
    card.appendChild(spinner);

    const title = document.createElement("div");
    title.className = "rose-mod-import-title";
    title.textContent = t("Adding mod...");
    card.appendChild(title);

    if (payload.fileCount > 1) {
      const fileCount = document.createElement("div");
      fileCount.className = "rose-mod-import-file";
      fileCount.textContent = t("{count} mod files selected", { count: payload.fileCount });
      card.appendChild(fileCount);
    } else if (payload.fileName) {
      const fileName = document.createElement("div");
      fileName.className = "rose-mod-import-file";
      fileName.textContent = payload.fileName;
      fileName.title = payload.fileName;
      card.appendChild(fileName);
    }

    overlay.appendChild(card);
    document.body.appendChild(overlay);
  }

  function showModImportDone(payload) {
    const overlay = document.getElementById("rose-mod-import-loading");
    if (!overlay || overlay.classList.contains("is-done")) return;

    overlay.classList.add("is-done");
    const imported = Array.isArray(payload.imported) ? payload.imported : [];
    const errors = Array.isArray(payload.importErrors) ? payload.importErrors : [];
    const failed = errors.length > 0;
    // A mod added with parts Rose cannot apply may look wrong or not work at
    // all in game: an amber mark, never the check of a mod that will work
    // whole. It can still be used, and the card stays until the user says
    // they understood it may not look complete
    const missing = imported.filter((item) => item?.notes && (item.notes.leftOut || item.notes.unusable));
    // An error the user has to read: no fade, a close button instead
    if (failed) overlay.classList.add("has-errors");
    else if (missing.length) overlay.classList.add("has-warning");
    overlay.querySelector(".rose-mod-import-spinner").outerHTML = failed && !imported.length
      ? '<span class="rose-mod-import-error" aria-hidden="true">!</span>'
      : missing.length
        ? '<svg class="rose-mod-import-check is-warning" viewBox="0 0 52 52"><circle cx="26" cy="26" r="24"></circle><path d="M26 14v15"></path><path d="M26 37v1"></path></svg>'
        : '<svg class="rose-mod-import-check" viewBox="0 0 52 52"><circle cx="26" cy="26" r="24"></circle><path d="M15 27l7 7 15-15"></path></svg>';
    const title = failed && !imported.length
      ? t("Import failed")
      : missing.length
        ? imported.length > 1 ? t("Mods added, some with missing parts") : t("Mod added with missing parts")
        : payload.partial
          ? t("Some mods added")
          : imported.length > 1 ? t("Mods added") : t("Mod added");
    overlay.querySelector(".rose-mod-import-title").textContent = title;

    const card = overlay.querySelector(".rose-mod-import-card");
    const lines = [
      ...errors.map((item) => ({ className: "is-error", text: importErrorText(item) })),
      ...imported.flatMap(importNoteTexts).map((text) => ({ className: "is-note", text })),
    ];
    if (missing.length) {
      lines.push({ className: "is-warning", text: missing.length > 1
        ? t("You can still use them, but they may not look complete in game.")
        : t("You can still use it, but it may not look complete in game.") });
    }
    if (lines.length) {
      overlay.classList.add("has-notes");
      const list = document.createElement("div");
      list.className = "rose-mod-import-messages" + (lines.length === 1 ? " is-single" : "");
      list.setAttribute("role", failed ? "alert" : "status");
      lines.forEach((line) => {
        const row = document.createElement("div");
        row.className = line.className;
        row.textContent = line.text;
        list.appendChild(row);
      });
      card.appendChild(list);
    }
    if (failed || missing.length) {
      const close = document.createElement("button");
      close.type = "button";
      close.className = "rose-mod-import-close";
      close.textContent = failed ? t("Close") : t("OK, I understand");
      close.addEventListener("click", hideModImportLoading);
      card.appendChild(close);
      close.focus();
      return;
    }
    // Done: a click anywhere closes it now, rather than going to the client behind
    overlay.addEventListener("click", hideModImportLoading);
    modImportTimer = setTimeout(hideModImportLoading, lines.length ? MOD_IMPORT_NOTES_MS : MOD_IMPORT_DONE_MS);
  }

  // What Rose found while preparing an added mod: parts it cannot apply, and
  // a map mod whose own files are for another map than the one picked
  function importNoteTexts(item) {
    const notes = item && item.notes;
    if (!notes) return [];
    const name = item.modName || item.fileName || "";
    const lines = [];
    if (notes.madeFor) {
      lines.push(t("{name} is made for {map}: Rose uses it there", { name, map: notes.madeFor }));
    }
    if (notes.unusable) {
      lines.push(t("{name} cannot be applied to this game version", { name }));
    } else if (notes.leftOut) {
      lines.push(t("{name}: {count} part(s) will not be applied", { name, count: notes.leftOut }));
    }
    return lines;
  }

  // Rose is preparing the added mod (placing it for the game): the loading says so
  function showModImportProgress(payload) {
    const overlay = document.getElementById("rose-mod-import-loading");
    if (!overlay || overlay.classList.contains("is-done")) return;
    const title = overlay.querySelector(".rose-mod-import-title");
    if (title && payload && payload.stage === "preparing") {
      title.textContent = t("Preparing {name}...", { name: payload.modName || "" });
    }
  }

  // A failed import's line, with Rose's error text
  function importErrorText(item) {
    return t("Failed to import {name}: {error}", { name: item.fileName || "", error: item.error || "" });
  }

  function hideModImportLoading() {
    clearTimeout(modImportTimer);
    modImportTimer = null;
    const overlay = document.getElementById("rose-mod-import-loading");
    if (overlay) overlay.remove();
  }

  function handleFolderOpenedResponse(payload) {
    if (payload.success || payload.partial || payload.importErrors?.length) {
      const loadingLeft = MOD_IMPORT_MIN_LOADING_MS - (Date.now() - modImportShownAt);
      clearTimeout(modImportTimer);
      modImportTimer = setTimeout(() => showModImportDone(payload), Math.max(0, loadingLeft));
      requestManageCategories();
    } else {
      hideModImportLoading();
    }
    if (payload.cancelled) {
      log("info", "Mod import cancelled");
    } else if (payload.error) {
      log("error", `Failed to import mod: ${escapeHtml(payload.error)}`);
      // Could show an error message to user here
    } else {
      const importedCount = payload.imported ? payload.imported.length : 0;
      if (importedCount > 1 || payload.partial) {
        log("info", `Imported ${importedCount} mod(s)${payload.partial ? "; some failed" : ""}`);
      } else {
        log("info", `Imported mod: ${payload.modName || payload.path || "success"}`);
      }
    }
    if (payload.importErrors && payload.importErrors.length) {
      payload.importErrors.forEach((item) => {
        log("error", `Failed to import ${escapeHtml(item.fileName)}: ${escapeHtml(item.error)}`);
      });
    }
  }

  function openLogsFolder() {
    if (bridge) bridge.send({
      type: "open-logs-folder",
    });
    log("info", "Open logs folder requested");
  }

  function requestDiagnostics() {
    if (bridge) bridge.send({ type: "diagnostics-request" });
  }

  function openDiagnosticsDialog() {
    // If already open, close it
    const existing = document.getElementById("rose-diagnostics-dialog");
    if (existing) {
      existing.remove();
      diagnosticsDialog = null;
      return;
    }

    const dialog = document.createElement("div");
    dialog.id = "rose-diagnostics-dialog";
    dialog.style.position = "fixed";
    dialog.style.top = "0";
    dialog.style.left = "0";
    dialog.style.width = "100%";
    dialog.style.height = "100%";
    dialog.style.zIndex = "10002";
    dialog.style.pointerEvents = "none";
    document.body.appendChild(dialog);

    const backdrop = document.createElement("div");
    backdrop.style.position = "absolute";
    backdrop.style.top = "0";
    backdrop.style.left = "0";
    backdrop.style.width = "100%";
    backdrop.style.height = "100%";
    backdrop.style.background = "rgba(0, 0, 0, 0.6)";
    backdrop.style.pointerEvents = "auto";
    backdrop.addEventListener("click", (e) => {
      if (e.target === backdrop) {
        dialog.remove();
        diagnosticsDialog = null;
      }
    });
    dialog.appendChild(backdrop);

    const panel = document.createElement("div");
    panel.style.position = "absolute";
    // Center relative to the Settings flyout (not the whole client window)
    // Fallback to viewport center if the flyout can't be found.
    let centerX = window.innerWidth / 2;
    let centerY = window.innerHeight / 2;
    try {
      const settingsFlyout = document.getElementById(FLYOUT_ID);
      if (settingsFlyout) {
        const r = settingsFlyout.getBoundingClientRect();
        centerX = r.left + r.width / 2;
        centerY = r.top + r.height / 2;
      }
    } catch (e) {}

    panel.style.left = `${centerX}px`;
    panel.style.top = `${centerY}px`;
    panel.style.transform = "translate(-50%, -50%)";
    panel.style.width = "520px";
    panel.style.maxWidth = "92vw";
    panel.style.background = "#0b0f14";
    panel.style.border = "1px solid #463714";
    panel.style.boxShadow = "0 10px 30px rgba(0,0,0,0.6)";
    panel.style.padding = "14px";
    panel.style.pointerEvents = "auto";
    panel.style.position = "absolute";

    const title = document.createElement("div");
    title.textContent = t("Troubleshooting");
    title.style.color = "#cdbe91";
    title.style.fontFamily = "'Beaufort for LOL', serif";
    title.style.fontSize = "16px";
    title.style.marginBottom = "10px";
    panel.appendChild(title);

    // Top-right close button
    const closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.setAttribute("aria-label", t("Close"));
    closeBtn.textContent = "×";
    closeBtn.style.position = "absolute";
    closeBtn.style.top = "6px";
    closeBtn.style.right = "8px";
    closeBtn.style.width = "26px";
    closeBtn.style.height = "26px";
    closeBtn.style.lineHeight = "24px";
    closeBtn.style.padding = "0";
    closeBtn.style.border = "none";
    closeBtn.style.background = "#0b0f14";
    closeBtn.style.color = "#cdbe91";
    closeBtn.style.cursor = "pointer";
    closeBtn.style.borderRadius = "4px";
    closeBtn.style.fontFamily = "'Beaufort for LOL', serif";
    closeBtn.style.fontSize = "18px";
    closeBtn.addEventListener("click", () => {
      dialog.remove();
      diagnosticsDialog = null;
    });
    panel.appendChild(closeBtn);

    const body = document.createElement("div");
    body.id = "rose-diagnostics-body";
    body.style.color = "#cdbe91";
    body.style.fontFamily = "'Beaufort for LOL', serif";
    body.style.fontSize = "12px";
    body.style.whiteSpace = "normal";
    body.style.border = "1px solid #010a13";
    body.style.background = "#070a0e";
    body.style.padding = "10px";
    body.style.maxHeight = "220px";
    body.style.overflow = "auto";
    body.style.lineHeight = "1.35";
    body.textContent = t("Loading…");
    panel.appendChild(body);

    const foot = document.createElement("div");
    foot.id = "rose-diagnostics-foot";
    foot.style.marginTop = "8px";
    foot.style.color = "#7e6f4e";
    foot.style.fontFamily = "'Beaufort for LOL', serif";
    foot.style.fontSize = "11px";
    panel.appendChild(foot);

    backdrop.appendChild(panel);
    diagnosticsDialog = dialog;

    // After layout, clamp the panel inside the viewport (avoids off-screen when flyout is near an edge).
    try {
      requestAnimationFrame(() => {
        try {
          const pr = panel.getBoundingClientRect();
          const margin = 12;
          let dx = 0;
          let dy = 0;
          if (pr.left < margin) dx = margin - pr.left;
          if (pr.right > window.innerWidth - margin) dx = (window.innerWidth - margin) - pr.right;
          if (pr.top < margin) dy = margin - pr.top;
          if (pr.bottom > window.innerHeight - margin) dy = (window.innerHeight - margin) - pr.bottom;
          if (dx || dy) {
            const curLeft = parseFloat(panel.style.left) || centerX;
            const curTop = parseFloat(panel.style.top) || centerY;
            panel.style.left = `${curLeft + dx}px`;
            panel.style.top = `${curTop + dy}px`;
          }
        } catch (e) {}
      });
    } catch (e) {}

    requestDiagnostics();
    renderDiagnosticsDialog();
  }

  function renderDiagnosticsDialog() {
    if (!diagnosticsDialog) return;
    const body = document.getElementById("rose-diagnostics-body");
    const foot = document.getElementById("rose-diagnostics-foot");
    if (!body || !foot) return;

    const errors = Array.isArray(diagnosticsState.errors) ? diagnosticsState.errors : [];
    // In a screenshot, this line says which run of Rose the errors belong to
    const language = String(window.RoseI18n?.language || "en").replace("_", "-");
    const formatTime = (seconds, options) => {
      try {
        return new Date(seconds * 1000).toLocaleString(language, options);
      } catch (e) {
        return new Date(seconds * 1000).toLocaleString(undefined, options);
      }
    };
    const timeAgo = (seconds) => {
      const elapsed = Math.max(0, Date.now() / 1000 - seconds);
      const [value, unit] =
        elapsed < 3600 ? [Math.max(1, Math.round(elapsed / 60)), "minute"]
        : elapsed < 86400 ? [Math.round(elapsed / 3600), "hour"]
        : [Math.round(elapsed / 86400), "day"];
      try {
        return new Intl.RelativeTimeFormat(language, { numeric: "auto" }).format(-value, unit);
      } catch (e) {
        return new Intl.RelativeTimeFormat("en", { numeric: "auto" }).format(-value, unit);
      }
    };
    const sessionStart = diagnosticsState.sessionStart;
    const sessionHtml =
      typeof sessionStart === "number"
        ? `<div style="opacity:0.75; margin-bottom:8px;">${escapeHtml(
            t("This session: Rose v{version}, started {time}", {
              version: currentSettings?.version || "?",
              time: formatTime(sessionStart, { dateStyle: "short", timeStyle: "short" }),
            })
          )}</div>`
        : "";
    if (errors.length === 0) {
      body.innerHTML = `
        ${sessionHtml}
        <div style="opacity:0.85; margin-bottom:8px;">${escapeHtml(t("No recent errors."))}</div>
        <div style="opacity:0.75;">${escapeHtml(t("If something feels off, open the logs folder and share the latest log in a discord ticket."))}</div>
      `.trim();
    } else {
      const clamp = (n, min, max) => Math.max(min, Math.min(max, n));
      const fmtS = (n, digits = 2) => (typeof n === "number" && Number.isFinite(n) ? `${n.toFixed(digits)} s` : "");
      const curThreshold = typeof currentSettings?.threshold === "number" ? currentSettings.threshold : null;

      const escapeHtml = (value) =>
        String(value ?? "")
          .replace(/&/g, "&amp;")
          .replace(/</g, "&lt;")
          .replace(/>/g, "&gt;")
          .replace(/"/g, "&quot;")
          .replace(/'/g, "&#39;");

      const describe = (e) => {
        const raw = String(e?.text || "").trim();
        const code = String(e?.code || "").trim();

        const isInjectionThreshold =
          code === "BASE_SKIN_FORCE_SLOW" ||
          code === "BASE_SKIN_VERIFY_FAILED" ||
          /Injection\s*Threshold/i.test(raw);

        if (isInjectionThreshold) {
          const thresholdAtMax =
            typeof curThreshold === "number" && Number.isFinite(curThreshold) && curThreshold >= (2.0 - 1e-6);
          const stats = diagnosticsState.baseSkinStats;
          const hasTrackerData = stats && typeof stats.p90_ms === "number" && stats.confirmed_count > 0;
          const recMs = hasTrackerData ? stats.recommended_threshold_ms : (e.recommendedThresholdMs || null);
          const recS = typeof recMs === "number" ? (recMs / 1000).toFixed(2) : null;

          let fixText;
          if (thresholdAtMax) {
            fixText = t("Fix: you're already at the maximum Injection Threshold, so the client itself is very slow to confirm the skin change. Close heavy apps, then retry. If it keeps happening, report it with your Rose logs.");
          } else if (hasTrackerData) {
            fixText = t('Fix: based on {games} game(s), base skin confirmation takes up to {ms}ms (p90). Recommended threshold: {seconds}s. Use the "Apply recommended" button below, or increase "Injection Threshold" manually.', { games: stats.confirmed_count, ms: stats.p90_ms, seconds: recS });
          } else {
            fixText = t('Fix: increase "Injection Threshold (seconds)" and click Save. If the warning is still there, increase it again and Save again. Once the warning is gone, retry your skin selection.');
          }

          return {
            title:
              code === "BASE_SKIN_VERIFY_FAILED"
                ? t("Base skin verification failed (selected skin may not apply)")
                : t("Base skin forcing took too long (skin may not appear)"),
            details: [
              code === "BASE_SKIN_VERIFY_FAILED"
                ? t("What it means: the client didn't confirm the base skin change in time.")
                : t("What it means: forcing the base skin took too long, so the selected skin may not show."),
              fixText,
            ],
          };
        }

        if (code === "GAME_FILES_NEED_REPAIR") {
          return {
            title: t("League's files could not be restored"),
            details: [
              t("What it means: Rose could not put back League's original files after a game, or found game files still holding a skin from an earlier game."),
              t("Fix: repair the game: in the Riot Client, open League of Legends > settings > Repair, and let it finish. Then play as usual."),
            ],
          };
        }

        if (code === "INJECTION_FILES_LOCKED") {
          return {
            title: t("A game file was in use by another program"),
            details: [
              t("What it means: Rose could not write the skin into League's files because another program had one of them open, so the game started without the skin."),
              t("Fix: an antivirus scanning League's files can cause this: add League's folder to its exclusions, then retry the next game."),
            ],
          };
        }

        if (code === "INJECTION_OLD_GAME_RUNNING") {
          return {
            title: t("A game from earlier is still running"),
            details: [
              t("What it means: a game you played before never closed: it still runs in the background and keeps League's files open, so Rose could not write the skin."),
              t("Fix: open Task Manager, end League of Legends.exe (or restart your PC), then play again."),
            ],
          };
        }

        if (code === "INJECTION_GAME_RUNNING") {
          return {
            title: t("The game had already started"),
            details: [
              t("What it means: the game was already running when Rose came to write the skin into its files, so it played without the skin."),
              t('Fix: retry the next game. If it keeps happening, increase "Injection Threshold (seconds)" and click Save.'),
            ],
          };
        }

        // Fallback: show raw error text as-is.
        return {
          title: raw ? tAny(raw) : t("(unknown error)"),
          details: [],
        };
      };

      const headerHtml = `
        ${sessionHtml}
        <div style="display:flex; flex-direction:column; gap:4px; margin-bottom:10px;">
          <div style="font-weight:700;">${escapeHtml(t("Errors (most recent first)"))}</div>
          <div style="opacity:0.75;">${escapeHtml(t("Tip: after changing a setting, click {save}, then retry.")).replace("{save}", `<span style="font-weight:700;">${escapeHtml(t("Save"))}</span>`)}</div>
        </div>
      `.trim();

      const itemHtml = (e, idx, earlier) => {
          const ts = String(e?.ts || "").trim();
          const at = typeof e?.at === "number" ? e.at : null;
          // This session's: the date and time (Rose runs for days, and a setup problem
          // can be carried from an earlier session). An earlier one's: how long ago, the date on hover
          const when = at == null ? ts : earlier ? timeAgo(at) : formatTime(at, { dateStyle: "short", timeStyle: "short" });
          const desc = describe(e);
          const title = escapeHtml(desc.title);
          const tsHtml = when ? `<span style="opacity:0.75;" title="${escapeHtml(ts)}">${escapeHtml(when)}</span>` : "";

          const detailsHtml = (desc.details || [])
            .map((d) => `<li style="margin:2px 0;">${escapeHtml(d)}</li>`)
            .join("");

          return `
            <div style="border:1px solid rgba(70,55,20,0.55); background: rgba(1,10,19,0.35); padding:8px; margin-bottom:8px;">
              <div style="display:flex; gap:8px; align-items:baseline; margin-bottom:6px;">
                <span style="font-weight:800; color:#c89b3c;">${idx + 1}.</span>
                ${tsHtml}
                <span style="font-weight:700; flex:1;">${title}</span>
                <button class="rose-diagnostics-delete" data-key="${escapeHtml(e?.key || e?.text || "")}" title="${escapeHtml(t("Delete this error"))}" style="
                  border:none; background:none; color:#cdbe91; cursor:pointer; padding:0 2px; font-size:14px; line-height:1;
                ">&#x2715;</button>
              </div>
              ${
                detailsHtml
                  ? `<ul style="margin:0; padding-left:18px;">${detailsHtml}</ul>`
                  : `<div style="opacity:0.8;">${escapeHtml(tAny(String(e?.text || "").trim()) || t("No additional details."))}</div>`
              }
            </div>
          `.trim();
        };

      const current = errors.filter((e) => e?.thisSession !== false);
      const earlier = errors.filter((e) => e?.thisSession === false);
      const currentHtml = current.length
        ? current.map((e, idx) => itemHtml(e, idx, false)).join("")
        : `<div style="opacity:0.85; margin-bottom:8px;">${escapeHtml(t("No errors in this session."))}</div>`;
      // Stays open across the refreshes while the user reads it
      const earlierOpen = !!body.querySelector("#rose-diagnostics-earlier")?.open;
      const earlierHtml = earlier.length
        ? `
          <details id="rose-diagnostics-earlier" style="margin-top:6px; opacity:0.6;"${earlierOpen ? " open" : ""}>
            <summary style="cursor:pointer; margin-bottom:6px;">${escapeHtml(
              t("Earlier sessions ({count}), not from this run of Rose", { count: earlier.length })
            )}</summary>
            ${earlier.map((e, idx) => itemHtml(e, idx, true)).join("")}
          </details>
        `.trim()
        : "";

      body.innerHTML = `${headerHtml}${currentHtml}${earlierHtml}`;
      body.querySelectorAll(".rose-diagnostics-delete").forEach((btn) => {
        btn.addEventListener("click", () => deleteDiagnostics([btn.dataset.key]));
      });
    }

    foot.innerHTML = "";
    if (errors.length > 0) {
      const clearAll = document.createElement("button");
      clearAll.textContent = t("Clear all");
      clearAll.style.cssText = `
        padding:2px 10px; border:1px solid #463714; background:#1e2328;
        color:#cdbe91; cursor:pointer; font-family:'Beaufort for LOL',serif; font-size:12px;
      `;
      clearAll.addEventListener("click", () => {
        if (bridge) bridge.send({ type: "diagnostics-clear" });
      });
      foot.appendChild(clearAll);
    }
  }

  function deleteDiagnostics(keys) {
    const wanted = keys.filter(Boolean);
    if (!bridge || wanted.length === 0) return;
    bridge.send({ type: "diagnostics-delete", keys: wanted });
  }

  function renderThresholdBenchmark() {
    const el = document.getElementById("rose-threshold-benchmark");
    if (!el) return;

    const stats = diagnosticsState.baseSkinStats;
    const hasStats = stats && typeof stats.confirmed_count === "number" && stats.confirmed_count > 0;

    if (!hasStats) {
      el.innerHTML = "";
      return;
    }

    const recMs = stats.recommended_threshold_ms;
    const recS = typeof recMs === "number" ? (recMs / 1000).toFixed(2) : null;
    const curThresholdVal = typeof currentSettings?.threshold === "number" ? currentSettings.threshold : null;
    const needsIncrease = recS !== null && curThresholdVal !== null && curThresholdVal < parseFloat(recS) - 0.001;
    // A lower value only when Rose has enough games to back it (base_skin_tracker.py)
    const canDecrease = recS !== null && curThresholdVal !== null && stats.can_recommend_lower === true &&
      curThresholdVal > parseFloat(recS) + 0.001;
    const games = stats.confirmed_count;
    const label = games > 1 ? t("{count} games", { count: games }) : t("{count} game", { count: games });

    let html;
    if (needsIncrease || canDecrease) {
      const recommended = `<span style="color:#c89b3c; font-weight:700;">${recS}s</span>`;
      html = `<span style="color:#c8aa6e;">${escapeHtml(t("Based on {games}, we recommend {value}", { games: label })).replace("{value}", recommended)}</span>`;
      html += ` <button id="rose-apply-recommended-btn" style="
        margin-left:4px; padding:1px 8px; border:1px solid #463714; background:#1e2328;
        color:#cdbe91; cursor:pointer; font-family:'Beaufort for LOL',serif; font-size:11px;
        vertical-align:middle;
      ">${escapeHtml(t("Apply"))}</button>`;
    } else {
      html = `<span style="color:#5b9a32;">${escapeHtml(t("Your threshold looks good (based on {games})", { games: label }))}</span>`;
    }

    el.innerHTML = html;

    const applyBtn = document.getElementById("rose-apply-recommended-btn");
    if (applyBtn) {
      applyBtn.addEventListener("click", () => {
        if (bridge) {
          bridge.send({ type: "diagnostics-apply-recommended" });
          applyBtn.textContent = t("Applied!");
          applyBtn.disabled = true;
          applyBtn.style.opacity = "0.6";
          setTimeout(() => {
            if (bridge) bridge.send({ type: "settings-request" });
            requestDiagnostics();
          }, 500);
        }
      });
    }
  }

  function openPenguLoaderUI() {
    if (bridge) bridge.send({
      type: "open-pengu-loader-ui",
    });
    log("info", "Open Pengu Loader UI requested");
  }

  function closeSettingsPanel() {
    closeLanguageMenu();
    if (!settingsPanel) return;

    // Disable selected nav item
    const navItem = document.querySelector(".menu_item_Golden");
    if (navItem) {
      navItem.removeAttribute("active")
    }

    // Restore last active item
    const lastActiveNavItem = document.querySelector(".main-nav-bar > * > lol-uikit-navigation-item[roseLastActive]");
    if (lastActiveNavItem) {
      lastActiveNavItem.removeAttribute("roseLastActive")
      lastActiveNavItem.setAttribute("active", true);
    }

    // Cancel any pending reposition timer to avoid a "one-frame" flicker after closing.
    try {
      if (_flyoutRepositionTimer) {
        clearTimeout(_flyoutRepositionTimer);
        _flyoutRepositionTimer = null;
      }
    } catch (e) {}

    // If troubleshooting dialog is open, close it too (it is a separate fixed overlay).
    try {
      const diag = document.getElementById("rose-diagnostics-dialog");
      if (diag) diag.remove();
      diagnosticsDialog = null;
    } catch (e) {}

    const cleanup = () => {
      try {
        if (settingsPanel) settingsPanel.remove();
      } catch (e) {}
      settingsPanel = null;
    };

    // Prefer the built-in flyout animation when available.
    let flyout = null;
    try {
      flyout = document.getElementById(FLYOUT_ID);
    } catch (e) {
      flyout = null;
    }

    if (flyout) {
      // Disable interactions immediately while closing.
      try {
        flyout.style.pointerEvents = "none";
      } catch (e) {}

      // Smooth close (avoid scale/pop + avoid one-frame re-appearance).
      try {
        const baseTransform = flyout.style.transform || "translateX(-50%)";
        flyout.style.willChange = "opacity, transform";
        flyout.style.transition =
          "opacity 180ms cubic-bezier(0.22, 1, 0.36, 1), transform 180ms cubic-bezier(0.22, 1, 0.36, 1)";

        // Apply end-state on next frame so the transition reliably runs.
        requestAnimationFrame(() => {
          try {
            flyout.style.opacity = "0";
            flyout.style.transform = `${baseTransform} translateY(-6px)`;
          } catch (e) {}
        });

        // Cleanup after the transition.
        setTimeout(cleanup, 220);
        return;
      } catch (e) {
        // If something goes wrong, fall back to immediate cleanup.
        cleanup();
        return;
      }
    }

    cleanup();
  }

  // Listen for open settings event from ROSE-UI
  window.addEventListener("rose-open-settings", (e) => {
    const navItem =
      e.detail?.navItem ||
      document.querySelector(
        "lol-uikit-navigation-item.menu_item_Golden.Rose"
      );
    if (navItem) {
      // Toggle: if panel is already open, close it
      if (settingsPanel && document.getElementById(PANEL_ID)) {
        closeSettingsPanel();
      } else {
        createSettingsFlyout(navItem);
      }
    } else {
      log(
        "warn",
        "Could not find Golden Rose nav item to position settings panel"
      );
    }
  });

  // Inject CSS
  function injectCSS() {
    // Remove existing CSS if it exists (to update with correct port)
    const existingStyle = document.getElementById("rose-settings-panel-css");
    if (existingStyle) {
      existingStyle.remove();
    }

    const style = document.createElement("style");
    style.id = "rose-settings-panel-css";
    style.textContent = getCSSRules();
    document.head.appendChild(style);
  }

  let _initializing = false;
  let _initialized = false;
  let _retryCount = 0;
  const MAX_RETRIES = 100; // Maximum number of retry attempts

  async function init() {
    // Prevent multiple concurrent initializations (but allow recursive retry)
    if (_initialized) {
      return;
    }
    // If already initializing, only proceed if this is a recursive retry call
    // (indicated by document being ready now when it wasn't before)
    if (_initializing) {
      // Allow recursive call to proceed only if document is now ready
      if (!document || !document.head) {
        // Check retry limit to prevent unbounded retries
        if (_retryCount >= MAX_RETRIES) {
          log("error", `Init failed: Maximum retry count (${MAX_RETRIES}) reached. Document still not ready.`);
          _initializing = false;
          _retryCount = 0; // Reset for next attempt
          return;
        }
        _retryCount++;
        // Still not ready, schedule another retry
        requestAnimationFrame(() => {
          init().catch(err => {
            log("error", "Init failed:", err);
            _initializing = false;
          });
        });
        return;
      }
      // Document is now ready, proceed with initialization
    } else {
      // First call - set flag BEFORE document check to prevent race condition
      _initializing = true;
      // Don't reset retry counter here - it should persist across retries
      // Only reset on successful initialization

      if (!document || !document.head) {
        // Check retry limit BEFORE incrementing to prevent unbounded retries
        if (_retryCount >= MAX_RETRIES) {
          log("error", `Init failed: Maximum retry count (${MAX_RETRIES}) reached. Document still not ready.`);
          _initializing = false;
          _retryCount = 0; // Reset for next attempt
          return;
        }
        _retryCount++;
        // Use synchronous wrapper to prevent multiple concurrent schedules
        requestAnimationFrame(() => {
          init().catch(err => {
            log("error", "Init failed:", err);
            _initializing = false;
          });
        });
        return;
      }
    }
    try {
      // Wait for the shared bridge to become available
      bridge = await waitForBridge();

      // Inject CSS after bridge is loaded (so it has the correct port number)
      injectCSS();

      // Subscribe to all message types
      bridge.subscribe("settings-data", handleSettingsData);
      bridge.subscribe("settings-saved", handleSettingsSaved);
      bridge.subscribe("diagnostics-data", handleDiagnosticsData);
      bridge.subscribe("diagnostics-cleared-category", () => requestDiagnostics());
      bridge.subscribe("diagnostics-cleared", () => requestDiagnostics());
      bridge.subscribe("phase-change", handleReconnectPhaseChange);
      bridge.subscribe("diagnostics-tracker-cleared", () => requestDiagnostics());
      bridge.subscribe("diagnostics-applied-recommended", () => requestDiagnostics());
      bridge.subscribe("path-validation-result", handlePathValidationResult);
      bridge.subscribe("champions-list-response", handleChampionsListResponse);
      bridge.subscribe("champion-skins-response", handleChampionSkinsResponse);
      bridge.subscribe("mod-import-started", showModImportLoading);
      bridge.subscribe("mod-import-progress", showModImportProgress);
      bridge.subscribe("folder-opened-response", handleFolderOpenedResponse);
      bridge.subscribe("game-maps-response", handleGameMapsResponse);
      // A Rose that closes mid-import never answers it
      bridge.onDisconnect(hideModImportLoading);
      bridge.subscribe("manage-categories-response", handleManageCategoriesResponse);
      bridge.subscribe("release-notes", renderReleaseNotes);
      bridge.subscribe("mods-refresh-state", handleModsRefreshState);
      bridge.subscribe("mods-refresh-progress", handleModsRefreshProgress);
      bridge.subscribe("mods-refresh-result", handleModsRefreshResult);
      bridge.subscribe("phase-change", handleModsRefreshPhase);
      bridge.subscribe("manage-champion-mods-response", handleManageSkinModsResponse);
      bridge.subscribe("manage-category-mods-response", handleManageCategoryModsResponse);
      bridge.subscribe("champion-mod-image-updated", handleChampionModImageUpdated);
      bridge.subscribe("champion-mods-bulk-deleted", handleChampionModsBulkDeleted);
      bridge.subscribe("category-mods-bulk-deleted", handleCategoryModsBulkDeleted);
      bridge.subscribe("champion-mod-deleted", handleChampionModDeleted);
      bridge.subscribe("category-mod-deleted", handleCategoryModDeleted);
      bridge.subscribe("champion-mod-renamed", handleChampionModRenamed);
      bridge.subscribe("category-mod-renamed", handleCategoryModRenamed);

      // On every (re)connect, sync state
      bridge.onReady(() => {
        requestSettings();
        requestDiagnostics();
        requestModsRefreshState();
        startBadgeObserver();
        startReconnectObserver();

        // Poll diagnostics so warnings appear without opening the panel.
        if (!_diagnosticsPollId) {
          _diagnosticsPollId = setInterval(() => {
            try {
              if (!bridge || !bridge.ready) return;
              if (typeof document !== "undefined" && document.hidden) return;
              requestDiagnostics();
            } catch (e) {
              warnOnce("Could not refresh Troubleshooting", e);
            }
          }, 15000);
        }
      });

      log("info", "Settings panel plugin initialized");
      _initialized = true;
      _retryCount = 0; // Reset retry counter on success
    } catch (err) {
      log("error", "Init failed:", err);
      throw err; // Re-throw to propagate error to .catch() handlers
    } finally {
      _initializing = false;
    }
  }

  if (typeof document === "undefined") {
    log("warn", "document unavailable; aborting");
    return;
  }

  if (document.readyState === "loading") {
    document.addEventListener(
      "DOMContentLoaded",
      () => {
        init().catch((err) => {
          log("error", "Init failed:", err);
        });
      },
      { once: true }
    );
  } else {
    init().catch((err) => {
      log("error", "Init failed:", err);
    });
  }
})();
