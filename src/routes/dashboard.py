"""Operator dashboard served at GET / — a single self-contained HTML
page that polls the manager's own JSON endpoints and renders printers
+ POS terminals in a live-refreshing table.

The API key is rendered into the page so the JS can call the gated
routes. That's not a leak — the key is the same DEFAULT_API_KEY
constant shipped with every install. It's a low-effort handshake, not
a secret.
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from src.constants import DEFAULT_API_KEY
from src.models.printer import LABEL_HEIGHT_MM_RANGE, LABEL_WIDTH_MM_RANGE, RECEIPT_PAPER_WIDTHS_MM

router = APIRouter()

#: The page may not be framed by any other page (old and new header).
FRAME_REFUSAL = {"X-Frame-Options": "DENY", "Content-Security-Policy": "frame-ancestors 'none'"}


_HTML_TEMPLATE = r"""<!doctype html>
<html lang="uk">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Handler Device Manager</title>
<style>
  :root {
    --bg: #fafafa; --panel: #fff; --text: #1f2328; --muted: #6b7280;
    --border: #e5e7eb; --green: #1a7f37; --red: #cf222e; --amber: #bf8700;
    --blue: #0969da;
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --bg: #0d1117; --panel: #161b22; --text: #e6edf3; --muted: #8d96a0;
      --border: #30363d; --green: #3fb950; --red: #f85149; --amber: #d29922;
      --blue: #58a6ff;
    }
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; padding: 24px;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    background: var(--bg); color: var(--text); font-size: 14px; line-height: 1.45;
  }
  .wrap { max-width: 1200px; margin: 0 auto; }
  header {
    display: flex; align-items: center; justify-content: space-between;
    margin-bottom: 16px; gap: 16px; flex-wrap: wrap;
  }
  h1 { margin: 0; font-size: 18px; display: flex; align-items: center; gap: 8px; }
  .dot { width: 10px; height: 10px; border-radius: 50%; background: var(--muted); display: inline-block; }
  .dot.ok { background: var(--green); }
  .dot.err { background: var(--red); }
  .meta { color: var(--muted); font-size: 12px; display: flex; gap: 16px; flex-wrap: wrap; align-items: center; }
  .meta code { font-family: ui-monospace, "SF Mono", Menlo, monospace; }
  .lang-toggle { display: inline-flex; align-items: center; gap: 4px; }
  .lang-btn {
    background: none; border: none; color: var(--muted); cursor: pointer;
    font-size: 12px; font-weight: 600; padding: 2px 4px; font-family: inherit;
    text-transform: uppercase; letter-spacing: 0.04em;
  }
  .lang-btn:hover { color: var(--text); }
  .lang-btn.active { color: var(--blue); text-decoration: underline; }
  .lang-sep { color: var(--border); }
  .controls {
    display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 16px;
    padding: 12px 16px;
    background: var(--panel); border: 1px solid var(--border); border-radius: 8px;
    align-items: center;
  }
  .controls-label { color: var(--muted); font-size: 12px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.04em; margin-right: 4px; }
  .btn {
    display: inline-flex; align-items: center; gap: 6px;
    padding: 6px 14px; border-radius: 6px; font-size: 13px; font-weight: 500;
    cursor: pointer; border: 1px solid transparent; transition: opacity 0.15s;
    white-space: nowrap;
  }
  .btn:disabled { opacity: 0.5; cursor: not-allowed; }
  .btn-default {
    background: var(--panel); border-color: var(--border); color: var(--text);
  }
  .btn-default:hover:not(:disabled) { border-color: var(--muted); }
  .btn-update {
    background: var(--amber); color: #fff; border-color: transparent;
  }
  .btn-update:hover:not(:disabled) { opacity: 0.85; }
  .btn-danger {
    background: transparent; color: #ef4444; border-color: rgba(239,68,68,0.4);
    padding: 4px 8px; font-size: 12px;
  }
  .btn-danger:hover:not(:disabled) { background: rgba(239,68,68,0.1); }
  .modal-backdrop {
    position: fixed; inset: 0; background: rgba(0,0,0,0.45);
    display: flex; align-items: center; justify-content: center;
    z-index: 50;
  }
  .modal {
    background: var(--panel); border: 1px solid var(--border);
    border-radius: 8px; padding: 24px; max-width: 480px; width: 92%;
    box-shadow: 0 24px 48px rgba(0,0,0,0.2);
  }
  .modal h2 { margin: 0 0 8px 0; font-size: 16px; }
  .modal-desc { color: var(--muted); font-size: 13px; margin: 0 0 16px 0; }
  .modal-desc code { background: rgba(127,127,127,0.15); padding: 1px 4px; border-radius: 3px; }
  .modal-row {
    display: flex; flex-direction: column; gap: 4px;
    margin-bottom: 12px; font-size: 13px;
  }
  .modal-row > span:first-child { color: var(--muted); font-size: 12px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.04em; }
  .modal-row input {
    padding: 8px 10px; border-radius: 6px;
    border: 1px solid var(--border); background: var(--bg); color: var(--text);
    font-family: ui-monospace, "SF Mono", Menlo, monospace; font-size: 13px;
  }
  .modal-row input:focus { outline: 2px solid var(--blue); outline-offset: -1px; }
  .modal-actions { display: flex; gap: 8px; justify-content: flex-end; margin-top: 16px; }
  .muted { color: var(--muted); }
  .ok-text { color: var(--green); font-weight: 600; }
  .err-text { color: var(--red); font-weight: 600; }
  .badge {
    display: inline-block; margin-left: 6px; padding: 1px 6px;
    border-radius: 4px; font-size: 11px; font-weight: 600;
    background: rgba(63, 185, 80, 0.18); color: var(--green);
  }
  section {
    background: var(--panel); border: 1px solid var(--border);
    border-radius: 8px; padding: 16px; margin-bottom: 16px;
  }
  section h2 {
    margin: 0 0 12px 0; font-size: 14px; color: var(--muted);
    text-transform: uppercase; letter-spacing: 0.04em;
    display: flex; align-items: center; justify-content: space-between;
  }
  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  th, td { text-align: left; padding: 8px 12px; border-bottom: 1px solid var(--border); }
  tbody tr:last-child td { border-bottom: 0; }
  th { color: var(--muted); font-weight: 600; font-size: 11px; text-transform: uppercase; letter-spacing: 0.04em; }
  td.id { font-family: ui-monospace, "SF Mono", Menlo, monospace; color: var(--muted); font-size: 12px; }
  .badge { display: inline-block; padding: 2px 8px; border-radius: 4px; font-size: 11px; font-weight: 600; }
  .badge.ok  { background: rgba(63,185,80,.15); color: var(--green); }
  .badge.err { background: rgba(248,81,73,.15);  color: var(--red); }
  .badge.muted { background: var(--border); color: var(--muted); }
  .badge.warn { background: rgba(191,135,0,.15); color: var(--amber); }
  .empty { color: var(--muted); font-style: italic; padding: 16px 12px; text-align: center; }
  .toast {
    position: fixed; bottom: 24px; left: 50%; transform: translateX(-50%);
    background: var(--panel); border: 1px solid var(--border);
    border-radius: 8px; padding: 10px 20px; font-size: 13px;
    box-shadow: 0 4px 16px rgba(0,0,0,.12); opacity: 0;
    transition: opacity 0.2s; pointer-events: none; white-space: nowrap;
    z-index: 100;
  }
  .toast.show { opacity: 1; }
  .toast.ok   { border-color: var(--green); color: var(--green); }
  .toast.err  { border-color: var(--red);   color: var(--red); }
  .update-strip {
    display: none; align-items: center; gap: 10px; flex-wrap: wrap;
    background: rgba(191,135,0,.1); border: 1px solid var(--amber);
    border-radius: 8px; padding: 10px 16px; margin-bottom: 16px;
    font-size: 13px; color: var(--amber);
  }
  .update-strip.show { display: flex; }
  .error-banner {
    background: rgba(248,81,73,.1); border: 1px solid var(--red);
    color: var(--red); padding: 12px 16px; border-radius: 8px;
    margin-bottom: 16px; display: none;
  }
  .error-banner.show { display: block; }
  footer { color: var(--muted); font-size: 11px; text-align: center; margin-top: 24px; }
</style>
</head>
<body>
<div class="wrap">

  <header>
    <h1><span id="status-dot" class="dot"></span> Handler Device Manager</h1>
    <div class="meta">
      <span><span data-i18n="version_label">версія</span> <code id="version">—</code></span>
      <span><span data-i18n="updated_label">оновлено</span> <code id="updated">—</code></span>
      <span class="lang-toggle">
        <button id="lang-uk" class="lang-btn" type="button" onclick="setLang('uk')">UK</button>
        <span class="lang-sep">|</span>
        <button id="lang-en" class="lang-btn" type="button" onclick="setLang('en')">EN</button>
      </span>
    </div>
  </header>

  <div id="update-strip" class="update-strip">
    <span id="update-msg"></span>
    <button id="btn-update" class="btn btn-update" data-i18n="btn_update" onclick="doUpdate()">⬆ Оновити</button>
  </div>

  <div id="error-banner" class="error-banner"></div>

  <div class="controls">
    <span class="controls-label" data-i18n="controls_actions">Дії</span>
    <button class="btn btn-default" data-i18n="btn_refresh_status" onclick="refreshStatus(this)">↻ Оновити статус</button>
    <button class="btn btn-default" data-i18n="btn_scan_printers" onclick="scanPrinters(this)">🔍 Сканувати принтери</button>
    <button class="btn btn-default" data-i18n="btn_scan_terminals" onclick="scanTerminals(this)">🔍 Сканувати термінали</button>
    <button class="btn btn-default" data-i18n="btn_add_manual" onclick="openManualTerminalModal()">➕ Додати термінал вручну</button>
    <button class="btn btn-default" data-i18n="btn_add_printer_manual" onclick="openManualPrinterModal()">➕ Додати фіскальний принтер</button>
    <button class="btn btn-default" data-i18n="btn_logs" onclick="openLogs()">📋 Логи</button>
    <button class="btn btn-default" data-i18n="btn_usb" onclick="runUsbProbe()">🔌 USB діагностика</button>
    <!-- PET-972 — офлайн-режим Petshandler: лише у збірці, що має його рантайм. -->
    <button id="btn-offline" class="btn btn-default" data-i18n="btn_offline" onclick="openOfflineModal()" style="display:none;">🌐 Офлайн режим</button>
    <button id="btn-uplink" class="btn btn-default" onclick="openUplinkModal()"><span data-i18n="btn_uplink">📡 Віддалена діагностика</span><span id="uplink-badge" class="badge" data-i18n="uplink_badge_connected" style="display:none;">● підключено</span></button>
    <!-- BH-150 — видалення менеджера. Показуємо ЛИШЕ для встановленого
         мак-застосунку (/version віддає mac_app_install): у скриптовій
         інсталяції та на вінді знімають власні інсталятори, і кнопка, яка
         нічого не зніме, гірша за її відсутність. -->
    <!-- PET-1718 — macOS only: keep the Mac on mains power from sleeping. -->
    <button id="btn-keep-awake" class="btn btn-default" data-i18n="btn_keep_awake" onclick="openKeepAwakeModal()" style="display:none;">💤 Режим сну</button>
    <button id="btn-uninstall" class="btn btn-danger" data-i18n="btn_uninstall" onclick="doUninstall()" style="display:none;">🗑 Видалити менеджер</button>
  </div>

  <div id="manual-terminal-modal" class="modal-backdrop" style="display:none;">
    <div class="modal">
      <h2 data-i18n="mt_title">Додати термінал вручну</h2>

      <div style="display:flex; gap:8px; margin-bottom:14px;">
        <button id="mt-tabbtn-network" class="btn btn-default" data-i18n="mt_tab_network" onclick="mtTab('network')">🌐 Мережа</button>
        <button id="mt-tabbtn-usb" class="btn btn-default" data-i18n="mt_tab_usb" onclick="mtTab('usb')">🔌 USB</button>
      </div>

      <!-- NETWORK tab -->
      <div id="mt-tab-network">
        <p class="modal-desc" data-i18n="mt_desc">
          Резерв на випадок коли скан не побачив (CGNAT мобільного
          оператора, hotspot планшета з нестандартним subnet, окрема
          VLAN). IP терміналу дивись у його admin меню.
        </p>
        <label class="modal-row">
          <span data-i18n="mt_host_label">IP / Host</span>
          <input id="mt-host" type="text" data-i18n-ph="mt_host_ph" placeholder="10.245.122.201" />
        </label>
        <label class="modal-row">
          <span data-i18n="mt_port_label">Port</span>
          <input id="mt-port" type="number" value="3000" />
        </label>
        <label class="modal-row">
          <span data-i18n="mt_bank_label">Банк</span>
          <select id="mt-kind" onchange="mtKindChanged()">
            <optgroup label="SSI (Servus)">
              <option value="mono_pos">Monobank — SSI</option>
              <option value="generic_ssi">Інший SSI / Other SSI</option>
            </optgroup>
            <optgroup label="PrivatBank JSON">
              <option value="privat_pos">ПриватБанк — JSON</option>
            </optgroup>
            <optgroup label="Printec PosAPI">
              <option value="pumb_pos">ПУМБ — Printec PosAPI</option>
              <option value="raif_pos">Райффайзен — Printec PosAPI</option>
              <option value="printec_pos">Printec (PosAPI)</option>
            </optgroup>
            <optgroup label="BPOS">
              <option value="pivdenny_pos">Південний — BPOS1</option>
              <option value="sense_pos">Sense / Альфа — BPOS</option>
              <option value="generic_bpos">Інший BPOS</option>
            </optgroup>
            <optgroup label="Oschad ECR">
              <option value="oschad_pos">Ощадбанк — ECR</option>
            </optgroup>
          </select>
        </label>
        <label class="modal-row" id="mt-profile-row" style="display:none;">
          <span data-i18n="mt_profile_label">Профіль мерчанта (опційно)</span>
          <input id="mt-profile" type="text" placeholder="P0006366" />
        </label>
        <label class="modal-row">
          <span data-i18n="mt_nickname_label">Псевдонім (опційно)</span>
          <input id="mt-nickname" type="text" data-i18n-ph="mt_nickname_ph" placeholder="Бар / Каса 1" />
        </label>
        <div class="modal-actions">
          <button class="btn btn-default" data-i18n="btn_cancel" onclick="closeManualTerminalModal()">Скасувати</button>
          <button id="mt-save" class="btn btn-update" data-i18n="btn_mt_save" onclick="saveManualTerminal()">Додати</button>
        </div>
      </div>

      <!-- USB tab -->
      <div id="mt-tab-usb" style="display:none;">
        <p class="modal-desc" data-i18n="mt_usb_desc">
          USB-термінал (ПриватБанк) на Windows — це віртуальний COM-порт.
          Натисни «Пошук», обери порт і зареєструй. Термінал має бути в
          режимі ПК-USB-ECR (увімкнути через підтримку ПриватБанку).
        </p>
        <div style="margin-bottom:12px;">
          <button id="mt-serial-scan" class="btn btn-default" data-i18n="mt_usb_scan" onclick="scanSerialPorts(this)">🔍 Пошук USB-терміналів</button>
        </div>
        <label class="modal-row">
          <span data-i18n="mt_usb_port_label">COM-порт</span>
          <select id="mt-serial-port"><option value="" data-i18n="mt_usb_no_ports">— натисни «Пошук» —</option></select>
        </label>
        <label class="modal-row">
          <span data-i18n="mt_usb_baud_label">Швидкість</span>
          <select id="mt-serial-baud">
            <option value="115200">115200</option>
            <option value="9600">9600</option>
          </select>
        </label>
        <label class="modal-row">
          <span data-i18n="mt_bank_label">Банк</span>
          <select id="mt-serial-kind">
            <option value="privat_pos">ПриватБанк — JSON (COM)</option>
          </select>
        </label>
        <label class="modal-row">
          <span data-i18n="mt_nickname_label">Псевдонім (опційно)</span>
          <input id="mt-serial-nick" type="text" data-i18n-ph="mt_nickname_ph" placeholder="Каса USB" />
        </label>
        <div class="modal-actions">
          <button class="btn btn-default" data-i18n="btn_cancel" onclick="closeManualTerminalModal()">Скасувати</button>
          <button id="mt-serial-save" class="btn btn-update" data-i18n="btn_mt_save" onclick="saveSerialTerminal()">Додати</button>
        </div>
      </div>
    </div>
  </div>

  <div id="manual-printer-modal" class="modal-backdrop" style="display:none;">
    <div class="modal">
      <h2 data-i18n="mp_title">Додати фіскальний принтер вручну</h2>
      <p class="modal-desc" data-i18n="mp_desc">
        Італійський Epson RT-принтер (Fiscal ePOS-Print через HTTP) не
        знаходиться автопошуком. Додайте його за IP та портом fpmate
        (зазвичай 80; емулятор — 8095).
      </p>
      <label class="modal-row">
        <span data-i18n="mp_host_label">IP / Host</span>
        <input id="mp-host" type="text" data-i18n-ph="mp_host_ph" placeholder="192.168.1.120" />
      </label>
      <label class="modal-row">
        <span data-i18n="mp_port_label">Port</span>
        <input id="mp-port" type="number" value="80" />
      </label>
      <label class="modal-row">
        <span data-i18n="mp_nickname_label">Псевдонім (опційно)</span>
        <input id="mp-nickname" type="text" data-i18n-ph="mp_nickname_ph" placeholder="RT принтер" />
      </label>
      <div class="modal-actions">
        <button class="btn btn-default" data-i18n="btn_cancel" onclick="closeManualPrinterModal()">Скасувати</button>
        <button id="mp-save" class="btn btn-update" data-i18n="btn_mp_save" onclick="saveManualPrinter()">Додати</button>
      </div>
    </div>
  </div>

  <div id="uplink-modal" class="modal-backdrop" style="display:none;">
    <div class="modal">
      <h2 data-i18n="uplink_title">Віддалена діагностика</h2>
      <p class="modal-desc">
        <span data-i18n="uplink_desc1">Стрімить логи менеджера на</span>
        <code>manager.barhandler.com</code>
        <span data-i18n="uplink_desc2">і дозволяє підтримці запускати безпечні діагностичні команди
        (USB-сканування, перевірка мережі, перевірка терміналу,
        тест підключення). Без чутливих даних — api-key редактиться.</span>
      </p>
      <label class="modal-row">
        <span data-i18n="uplink_status_label">Статус підключення</span>
        <span id="uplink-status" class="muted">—</span>
      </label>
      <label class="modal-row" id="uplink-detected-row">
        <span data-i18n="uplink_detected_label">Виявлений клієнт</span>
        <span id="uplink-detected" class="muted">—</span>
      </label>
      <p id="uplink-hint" class="modal-desc" data-i18n="uplink_hint" style="margin-top:8px;">
        Щоб активувати зʼєднання, відкрий свій POS-додаток
        (BarHandler / FitStudio / PetsHandler) у браузері — менеджер
        автоматично визначить tenant з домену клієнта.
      </p>
      <div class="modal-actions">
        <button class="btn btn-default" data-i18n="btn_close" onclick="closeUplinkModal()">Закрити</button>
        <button id="uplink-disable" class="btn btn-default" data-i18n="uplink_disable" onclick="saveUplink(false)" style="display:none;">Вимкнути</button>
        <button id="uplink-enable" class="btn btn-update" data-i18n="uplink_enable" onclick="saveUplink(true)">Підключити</button>
      </div>
    </div>
  </div>

  <div id="keep-awake-modal" class="modal-backdrop" style="display:none;">
    <div class="modal">
      <h2 data-i18n="keep_awake_title">Режим сну</h2>
      <p class="modal-desc" data-i18n="keep_awake_desc">Під час роботи від мережі компʼютер Mac не переходить у режим сну, поки працює менеджер пристроїв. Вимкнення дисплея та закриття кришки працюють як зазвичай; від батареї Mac засинає як зазвичай.</p>
      <label class="modal-row">
        <span data-i18n="keep_awake_status_label">Стан</span>
        <span id="keep-awake-status" class="muted">—</span>
      </label>
      <div class="modal-actions">
        <button class="btn btn-default" data-i18n="btn_close" onclick="closeKeepAwakeModal()">Закрити</button>
        <button id="keep-awake-disable" class="btn btn-default" data-i18n="keep_awake_disable" onclick="saveKeepAwake(false)" style="display:none;">Вимкнути</button>
        <button id="keep-awake-enable" class="btn btn-update" data-i18n="keep_awake_enable" onclick="saveKeepAwake(true)">Увімкнути</button>
      </div>
    </div>
  </div>

  <div id="offline-modal" class="modal-backdrop" style="display:none;">
    <div class="modal">
      <h2 data-i18n="offline_title">Офлайн режим</h2>
      <!-- FC-798 — which product's till: shown only when this computer has
           more than one (Petshandler and FitStudioCRM). -->
      <label class="modal-row" id="offline-product-row" style="display:none;">
        <span data-i18n="offline_product_label">Продукт</span>
        <select id="offline-product" onchange="switchOfflineProduct(this.value)"></select>
      </label>
      <p id="offline-desc" class="modal-desc" data-i18n="offline_desc">Каса Petshandler працює без інтернету: продажі, зміна й записи зберігаються на цьому компʼютері й надсилаються на сервер автоматично після відновлення звʼязку.</p>
      <label class="modal-row">
        <span data-i18n="offline_status_label">Статус</span>
        <span id="offline-status" class="muted">—</span>
      </label>
      <label class="modal-row" id="offline-shop-row">
        <span data-i18n="offline_shop_label">Заклад</span>
        <span id="offline-shop" class="muted">—</span>
      </label>
      <label class="modal-row" id="offline-data-row">
        <span data-i18n="offline_data_label">Дані станом на</span>
        <span id="offline-data" class="muted">—</span>
      </label>
      <label class="modal-row" id="offline-queue-row">
        <span data-i18n="offline_queue_label">Не синхронізовано операцій</span>
        <span id="offline-queue" class="muted">—</span>
      </label>
      <label class="modal-row" id="offline-number-row" style="display:none;">
        <span data-i18n="offline_number_label">Номер каси</span>
        <span id="offline-number" class="muted">—</span>
      </label>
      <!-- PET-1728 — the browsers allowed to sign for this till, revocable. -->
      <div id="offline-pairings-block" style="display:none; margin-top:8px;">
        <p class="modal-desc" data-i18n="pairings_title">Сторінки з дозволом на підпис фіскальних документів</p>
        <table>
          <tbody id="offline-pairings"></tbody>
        </table>
      </div>
      <p id="offline-hint" class="modal-desc" data-i18n="offline_hint" style="margin-top:8px;">Увімкнення офлайн-режиму: Petshandler → Налаштування → Інтеграції → Офлайн-режим → «Увімкнути офлайн-режим».</p>
      <div class="modal-actions">
        <button class="btn btn-default" data-i18n="btn_close" onclick="closeOfflineModal()">Закрити</button>
        <!-- PET-1055 — the till itself is one click away: without this the
             shop had to know http://127.0.0.1:9898 by heart. -->
        <a id="offline-open" class="btn btn-default" target="_blank" rel="noopener" data-i18n="offline_open" href="#" style="display:none;">Відкрити офлайн-касу</a>
        <button id="offline-sync" class="btn btn-default" data-i18n="offline_sync" onclick="syncOffline()" style="display:none;">Синхронізувати</button>
        <button id="offline-disable" class="btn btn-default" data-i18n="offline_disable" onclick="disableOffline()" style="display:none;">Вимкнути</button>
      </div>
    </div>
  </div>

  <!-- PET-1728 — a product page asks to sign fiscal documents from this
       computer; only this page can approve it. Shown while a request waits. -->
  <section id="pairing-panel" style="display:none; border-color: var(--amber);">
    <h2><span data-i18n="pairing_title">Запити на підпис фіскальних документів</span></h2>
    <p class="modal-desc" data-i18n="pairing_desc">Сторінка застосунку просить дозволу підписувати фіскальні документи ключем закладу на цьому компʼютері. Підтвердьте запит, лише якщо код збігається з кодом на екрані застосунку.</p>
    <table>
      <thead>
        <tr><th data-i18n="pairing_th_page">Сторінка</th><th data-i18n="offline_product_label">Продукт</th><th data-i18n="pairing_th_label">Опис</th><th data-i18n="pairing_th_code">Код</th><th data-i18n="th_actions">Дії</th></tr>
      </thead>
      <tbody id="pairing-requests"></tbody>
    </table>
  </section>

  <section id="logs-panel" style="display:none;">
    <h2>
      <span data-i18n="logs_title">Логи</span>
      <span style="font-weight:normal; font-size:0.9rem; margin-left:1rem;">
        <button class="btn btn-default" data-log="bhm" onclick="loadLog('bhm', this)">bhm.log</button>
        <button class="btn btn-default" data-log="boot" onclick="loadLog('boot', this)">bhm.boot.log</button>
        <button class="btn btn-default" data-log="update" onclick="loadLog('update', this)">update.log</button>
        <button class="btn btn-default" onclick="refreshLog()">↻</button>
        <button class="btn btn-default" onclick="closeLogs()">✕</button>
      </span>
    </h2>
    <pre id="log-content"
         style="background:#111;color:#ddd;padding:1rem;border-radius:6px;overflow:auto;max-height:60vh;font-size:0.8rem;line-height:1.3;white-space:pre-wrap;word-break:break-all;">—</pre>
  </section>

  <section id="found-printers-panel" style="display:none; border-color: var(--blue);">
    <h2>
      <span data-i18n="found_printers_title">Знайдені принтери — оберіть і зареєструйте</span>
      <button class="btn btn-default" onclick="hideFound('printers')">✕</button>
    </h2>
    <table>
      <thead>
        <tr><th data-i18n="th_name">Назва</th><th data-i18n="th_transport">Transport</th><th data-i18n="fp_role">Роль</th><th data-i18n="fp_paper">Папір</th><th data-i18n="fp_protocol">Мова</th><th data-i18n="th_actions">Дії</th></tr>
      </thead>
      <tbody id="found-printers"></tbody>
    </table>
  </section>

  <section id="found-terminals-panel" style="display:none; border-color: var(--blue);">
    <h2>
      <span data-i18n="found_terminals_title">Знайдені термінали — оберіть і зареєструйте</span>
      <button class="btn btn-default" onclick="hideFound('terminals')">✕</button>
    </h2>
    <table>
      <thead>
        <tr><th data-i18n="th_name">Назва</th><th data-i18n="th_address">Адреса</th><th data-i18n="th_bank">Банк</th><th data-i18n="ft_nickname">Псевдонім</th><th data-i18n="th_actions">Дії</th></tr>
      </thead>
      <tbody id="found-terminals"></tbody>
    </table>
  </section>

  <section>
    <h2>
      <span data-i18n="printers_title">Принтери</span>
    </h2>
    <table>
      <thead>
        <tr><th data-i18n="th_id">ID</th><th data-i18n="th_name">Назва</th><th data-i18n="th_role">Роль</th><th data-i18n="th_transport">Transport</th><th data-i18n="th_state">Стан</th><th data-i18n="th_actions">Дії</th></tr>
      </thead>
      <tbody id="printers"><tr><td class="empty" colspan="6" data-i18n="loading">завантаження…</td></tr></tbody>
    </table>
  </section>

  <section>
    <h2><span data-i18n="terminals_title">POS-термінали</span></h2>
    <table>
      <thead>
        <tr><th data-i18n="th_id">ID</th><th data-i18n="th_name">Назва</th><th data-i18n="th_bank">Банк</th><th data-i18n="th_address">Адреса</th><th data-i18n="th_default_merchant">Default merchant</th><th data-i18n="th_actions">Дії</th></tr>
      </thead>
      <tbody id="terminals"><tr><td class="empty" colspan="6" data-i18n="loading">завантаження…</td></tr></tbody>
    </table>
  </section>

  <footer data-i18n="footer">Polling /health, /devices, /terminal — кожні 2 секунди.</footer>
</div>

<div id="toast" class="toast"></div>

<script>
  const API_KEY = "__API_KEY__";
  const HEADERS = { "X-Api-Key": API_KEY, "Content-Type": "application/json" };

  const $ = (id) => document.getElementById(id);
  let currentVersion = null;
  let versionCheckTimer = null;

  // Bank kind → default port, and the kind list shown when registering a
  // discovered terminal. Kept in sync with TerminalKind / _ADAPTER_FOR_KIND.
  const KIND_PORT = {
    mono_pos: 3000, generic_ssi: 3000, privat_pos: 2000,
    printec_pos: 5001, pumb_pos: 5001, raif_pos: 5001, generic_posapi: 5001,
    pivdenny_pos: 8888, sense_pos: 8888, generic_bpos: 8888,
    oschad_pos: 7777,
  };
  const BANK_KINDS = [
    ["mono_pos", "Monobank — SSI"], ["generic_ssi", "Інший SSI / Other SSI"],
    ["privat_pos", "ПриватБанк — JSON"],
    ["pumb_pos", "ПУМБ — Printec PosAPI"], ["raif_pos", "Райффайзен — Printec PosAPI"],
    ["printec_pos", "Printec (PosAPI)"],
    ["pivdenny_pos", "Південний — BPOS1"], ["sense_pos", "Sense / Альфа — BPOS"],
    ["generic_bpos", "Інший BPOS"],
    ["oschad_pos", "Ощадбанк — ECR"],
  ];
  // Kinds whose registration takes a merchant profile (Printec PosAPI).
  const PROFILE_KINDS = ["printec_pos", "pumb_pos", "raif_pos", "generic_posapi"];
  function mtKindChanged() {
    const k = $("mt-kind").value;
    if (KIND_PORT[k]) $("mt-port").value = KIND_PORT[k];
    $("mt-profile-row").style.display = PROFILE_KINDS.includes(k) ? "" : "none";
  }

  // ---- i18n ----------------------------------------------------------------

  const I18N = {
    uk: {
      version_label: "версія",
      updated_label: "оновлено",
      btn_update: "⬆ Оновити",
      btn_uninstall: "🗑 Видалити менеджер",
      uninstall_confirm: "Зняти менеджер пристроїв із цього компʼютера?",
      uninstall_purge: "Видалити й налаштування разом із переліком пристроїв?\n\nСкасувати — лишити їх на місці.",
      uninstall_started: "Менеджер знімається",
      uninstall_error: "Не вдалося зняти: {err}",
      controls_actions: "Дії",
      btn_refresh_status: "↻ Оновити статус",
      btn_scan_printers: "🔍 Сканувати принтери",
      btn_scan_terminals: "🔍 Сканувати термінали",
      btn_add_manual: "➕ Додати термінал вручну",
      btn_logs: "📋 Логи",
      btn_usb: "🔌 USB діагностика",
      btn_uplink: "📡 Віддалена діагностика",
      btn_offline: "🌐 Офлайн режим",
      offline_title: "Офлайн режим",
      offline_desc: "Каса Petshandler працює без інтернету: продажі, зміна й записи зберігаються на цьому компʼютері й надсилаються на сервер автоматично після відновлення звʼязку.",
      offline_status_label: "Статус",
      offline_shop_label: "Заклад",
      offline_data_label: "Дані станом на",
      offline_queue_label: "Не синхронізовано операцій",
      offline_hint: "Увімкнення офлайн-режиму: Petshandler → Налаштування → Інтеграції → Офлайн-режим → «Увімкнути офлайн-режим».",
      offline_open: "Відкрити офлайн-касу",
      offline_disable: "Вимкнути",
      offline_off: "вимкнено",
      offline_on: "увімкнено, сервіс працює",
      offline_on_stopped: "увімкнено, сервіс не працює: {err}",
      offline_needs_pairing: "потрібне повторне увімкнення в Petshandler",
      offline_disable_confirm: "Вимкнути офлайн-режим на цьому компʼютері? Локальні дані закладу буде видалено.",
      offline_disabled: "Офлайн-режим вимкнено",
      offline_product_label: "Продукт",
      offline_number_label: "Номер каси",
      offline_sync: "Синхронізувати",
      offline_synced: "Синхронізацію виконано. Не синхронізовано операцій: {n}",
      offline_sync_failed: "Синхронізація не вдалася. Операції залишаються в черзі й будуть надіслані автоматично після відновлення звʼязку.",
      offline_desc_fitstudiocrm: "Каса FitStudioCRM працює без інтернету: продажі, зміна, реєстрація на заняття й нові клієнти зберігаються на цьому компʼютері й надсилаються на сервер автоматично після відновлення звʼязку.",
      offline_hint_fitstudiocrm: "Увімкнення офлайн-режиму: FitStudioCRM → Налаштування → вкладка «Офлайн-режим» → «Увімкнути офлайн-режим».",
      offline_needs_pairing_fitstudiocrm: "потрібне повторне увімкнення у FitStudioCRM",
      offline_needs_update: "черга зупинена: потрібне оновлення Девайс менеджера",
      pairing_title: "Запити на підпис фіскальних документів",
      pairing_desc: "Сторінка застосунку просить дозволу підписувати фіскальні документи ключем закладу на цьому компʼютері. Підтвердьте запит, лише якщо код збігається з кодом на екрані застосунку.",
      pairing_th_page: "Сторінка",
      pairing_th_label: "Опис",
      pairing_th_code: "Код",
      pairing_approve: "Підтвердити",
      pairing_refuse: "Відхилити",
      pairing_approved: "Доступ підтверджено",
      pairing_refused: "Запит відхилено",
      pairings_title: "Сторінки з дозволом на підпис фіскальних документів",
      pairing_revoke: "Скасувати дозвіл",
      pairing_revoke_confirm: "Скасувати дозвіл на підпис фіскальних документів для цієї сторінки? Для подальшої роботи доступ потрібно буде підтвердити знову.",
      pairing_revoked: "Дозвіл скасовано",
      uplink_badge_connected: "● підключено",
      mt_title: "Додати термінал вручну",
      mt_desc: "Резерв на випадок коли скан не побачив (CGNAT мобільного оператора, hotspot планшета з нестандартним subnet, окрема VLAN). IP терміналу дивись у його admin меню.",
      mt_host_label: "IP / Host",
      mt_host_ph: "10.245.122.201",
      mt_port_label: "Port",
      mt_bank_label: "Банк",
      mt_tab_network: "🌐 Мережа",
      mt_tab_usb: "🔌 USB",
      mt_usb_desc: "USB-термінал (ПриватБанк) на Windows — це віртуальний COM-порт. Натисни «Пошук», обери порт і зареєструй. Термінал має бути в режимі ПК-USB-ECR (увімкнути через підтримку ПриватБанку).",
      mt_usb_scan: "🔍 Пошук USB-терміналів",
      mt_usb_port_label: "COM-порт",
      mt_usb_baud_label: "Швидкість",
      mt_usb_no_ports: "— натисни «Пошук» —",
      mt_usb_none_found: "COM-портів не знайдено (постав драйвер / не Windows)",
      mt_usb_found: "Знайдено портів: {n}",
      mt_usb_pick_port: "Обери COM-порт",
      mt_opt_mono: "Monobank (SSI)",
      mt_opt_privat: "ПриватБанк (PB)",
      mt_opt_raif: "Райффайзен (SSI)",
      mt_opt_pivdenny: "Південний (SSI)",
      mt_opt_generic: "Інший SSI",
      mt_nickname_label: "Псевдонім (опційно)",
      mt_profile_label: "Профіль мерчанта (опційно)",
      btn_keep_awake: "💤 Режим сну",
      keep_awake_title: "Режим сну",
      keep_awake_desc: "Під час роботи від мережі компʼютер Mac не переходить у режим сну, поки працює менеджер пристроїв. Вимкнення дисплея та закриття кришки працюють як зазвичай; від батареї Mac засинає як зазвичай.",
      keep_awake_status_label: "Стан",
      keep_awake_on: "Mac не засинає під час роботи від мережі",
      keep_awake_off: "Вимкнено: Mac засинає за налаштуваннями системи",
      keep_awake_enable: "Увімкнути",
      keep_awake_disable: "Вимкнути",
      mt_nickname_ph: "Бар / Каса 1",
      btn_cancel: "Скасувати",
      btn_mt_save: "Додати",
      btn_add_printer_manual: "➕ Додати фіскальний принтер",
      mp_title: "Додати фіскальний принтер вручну",
      mp_desc: "Італійський Epson RT-принтер (Fiscal ePOS-Print через HTTP) не знаходиться автопошуком. Додайте його за IP та портом fpmate (зазвичай 80; емулятор — 8095).",
      mp_host_label: "IP / Host",
      mp_host_ph: "192.168.1.120",
      mp_port_label: "Port",
      mp_nickname_label: "Псевдонім (опційно)",
      mp_nickname_ph: "RT принтер",
      btn_mp_save: "Додати",
      toast_printer_added: "Принтер додано",
      uplink_title: "Віддалена діагностика",
      uplink_desc1: "Стрімить логи менеджера на",
      uplink_desc2: "і дозволяє підтримці запускати безпечні діагностичні команди (USB-сканування, перевірка мережі, перевірка терміналу, тест підключення). Без чутливих даних — api-key редактиться.",
      uplink_status_label: "Статус підключення",
      uplink_detected_label: "Виявлений клієнт",
      uplink_hint: "Щоб активувати зʼєднання, відкрий свій POS-додаток (BarHandler / FitStudio / PetsHandler) у браузері — менеджер автоматично визначить tenant з домену клієнта.",
      btn_close: "Закрити",
      uplink_disable: "Вимкнути",
      uplink_enable: "Підключити",
      logs_title: "Логи",
      printers_title: "Принтери",
      terminals_title: "POS-термінали",
      th_id: "ID",
      th_name: "Назва",
      th_role: "Роль",
      th_transport: "Transport",
      th_state: "Стан",
      th_actions: "Дії",
      th_bank: "Банк",
      th_address: "Адреса",
      th_default_merchant: "Default merchant",
      loading: "завантаження…",
      footer: "Polling /health, /devices, /terminal — кожні 2 секунди.",
      btn_remove: "🗑 Видалити",
      not_registered: "— не зареєстровано —",
      btn_refresh_address: "📡 Оновити адресу",
      btn_refresh_address_busy: "Пошук термінала…",
      duplicate_of: "Дублікат термінала {id}, доданого з серійним номером. Цей запис можна видалити.",
      toast_address_moved: "Адресу термінала оновлено: {from} → {to}",
      toast_address_unchanged: "Термінал відповідає за збереженою адресою {address}",
      toast_address_not_found: "Термінал із цим серійним номером не знайдено в мережі цього компʼютера. Перевірте, чи увімкнено термінал і чи підключено його до тієї самої мережі.",
      toast_address_no_serial: "Термінал додано за IP-адресою без серійного номера, тому його не можна знайти за серійним номером. Додайте термінал через сканування.",
      toast_address_failed: "Не вдалося оновити адресу термінала: {err}",
      toast_address_busy: "Термінал зараз виконує операцію з карткою. Оновіть адресу після її завершення.",
      confirm_remove_printer: "Видалити цей принтер із зареєстрованих?",
      confirm_remove_terminal: "Видалити цей термінал із зареєстрованих?",
      toast_printer_removed: "Принтер видалено",
      toast_terminal_removed: "Термінал видалено",
      toast_remove_failed: "Не вдалося видалити: {err}",
      toast_status_refreshed: "Статус оновлено",
      update_available: "Доступна нова версія v{latest} (зараз v{current})",
      toast_found_printers: "Знайдено принтерів: {n}",
      toast_found_terminals: "Знайдено терміналів: {n}",
      toast_scan_error: "Помилка сканування: {err}",
      found_printers_title: "Знайдені принтери — оберіть роль і зареєструйте",
      found_terminals_title: "Знайдені термінали — оберіть банк і зареєструйте",
      fp_role: "Роль",
      fp_paper: "Папір",
      fp_label_width: "Ширина, мм",
      fp_label_height: "Висота, мм",
      fp_label_size_invalid: "Вкажіть розмір паперу етикетки в цілих міліметрах: ширина {wmin}–{wmax}, висота {hmin}–{hmax}.",
      fp_protocol: "Мова",
      proto_auto: "авто",
      ft_nickname: "Псевдонім",
      btn_register: "✓ Зареєструвати",
      btn_registering: "Реєструємо…",
      role_receipt: "Чек",
      role_kitchen: "Кухня",
      role_label: "Етикетка",
      toast_registered: "Зареєстровано ✓ — синхронізується з застосунком",
      toast_register_failed: "Не вдалося зареєструвати: {err}",
      found_nothing: "Нічого не знайдено",
      log_loading: "Завантаження…",
      log_not_exists: "({path} ще не існує)",
      log_empty: "(порожньо)",
      error_prefix: "Помилка: {err}",
      usb_probe_start: "Запуск USB діагностики…",
      toast_enter_host: "Введи IP/host",
      btn_adding: "Додаємо…",
      toast_terminal_added: "Термінал додано",
      btn_starting: "Запускаємо…",
      update_started: "Оновлення запущено!",
      btn_restarting: "Перезапуск…",
      btn_wizard_open: "Пройдіть майстер…",
      update_downloading: "Завантажуємо та перевіряємо інсталятор. Це може тривати кілька хвилин.",
      update_downloaded: "Інсталятор перевірено та збережено. Запустіть його — менеджер оновиться автоматично.",
      update_error: "Помилка оновлення: {err}",
      update_no_recover: "Менеджер не піднявся після оновлення. Останній лог:",
      update_success: "Оновлено до v{cur} ✓",
      update_not_applied: "Оновлення не застосувалось — версія не змінилась (v{cur}). Лог:",
      update_still_going: "Оновлення ще йде, останні рядки логу:",
      update_wizard_waiting: "Інсталятор відкрито — пройдіть його, щоб оновлення застосувалось.",
      update_timeout: "Оновлення не завершилось за {s}с. Лог:",
      update_wizard_timeout: "Майстер установки так і не пройдено за {s}с — версія не змінилась. Лог:",
      uplink_connected: "підключено",
      uplink_disabled_socket: "вимкнено сокетом",
      uplink_disabled: "вимкнено",
      uplink_not_detected: "не виявлено",
      toast_saved: "Збережено",
      uplink_no_client: "Не виявлено клієнта — спочатку відкрий POS-додаток",
      uplink_error: "помилка: {err}",
      manager_unavailable: "Менеджер недоступний: {err}",
    },
    en: {
      version_label: "version",
      updated_label: "updated",
      btn_update: "⬆ Update",
      btn_uninstall: "🗑 Remove manager",
      uninstall_confirm: "Remove the device manager from this computer?",
      uninstall_purge: "Also delete the settings and the device list?\n\nCancel keeps them in place.",
      uninstall_started: "Removing the manager",
      uninstall_error: "Could not remove: {err}",
      controls_actions: "Actions",
      btn_refresh_status: "↻ Refresh status",
      btn_scan_printers: "🔍 Scan printers",
      btn_scan_terminals: "🔍 Scan terminals",
      btn_add_manual: "➕ Add terminal manually",
      btn_logs: "📋 Logs",
      btn_usb: "🔌 USB diagnostics",
      btn_uplink: "📡 Remote diagnostics",
      btn_offline: "🌐 Offline mode",
      offline_title: "Offline mode",
      offline_desc: "The Petshandler till works without the internet: sales, the shift and bookings are kept on this computer and sent to the server automatically once the connection is back.",
      offline_status_label: "Status",
      offline_shop_label: "Shop",
      offline_data_label: "Data as of",
      offline_queue_label: "Operations not synchronised",
      offline_hint: "To switch offline mode on: Petshandler → Settings → Integrations → Offline mode → «Enable offline mode».",
      offline_open: "Open the offline till",
      offline_disable: "Switch off",
      offline_off: "off",
      offline_on: "on, the service is running",
      offline_on_stopped: "on, the service is not running: {err}",
      offline_needs_pairing: "needs to be switched on again in Petshandler",
      offline_disable_confirm: "Switch offline mode off on this computer? The shop's local data will be removed.",
      offline_disabled: "Offline mode switched off",
      offline_product_label: "Product",
      offline_number_label: "Till number",
      offline_sync: "Synchronise",
      offline_synced: "Synchronisation done. Operations not synchronised: {n}",
      offline_sync_failed: "Synchronisation failed. The operations stay in the queue and will be sent automatically once the connection is back.",
      offline_desc_fitstudiocrm: "The FitStudioCRM till works without the internet: sales, the shift, class bookings and new clients are kept on this computer and sent to the server automatically once the connection is back.",
      offline_hint_fitstudiocrm: "To switch offline mode on: FitStudioCRM → Settings → the «Offline mode» tab → «Enable offline mode».",
      offline_needs_pairing_fitstudiocrm: "needs to be switched on again in FitStudioCRM",
      offline_needs_update: "the queue is stopped: the Device Handler needs an update",
      pairing_title: "Requests to sign fiscal documents",
      pairing_desc: "An app page asks for permission to sign fiscal documents with the shop's key on this computer. Approve the request only if the code matches the code shown in the app.",
      pairing_th_page: "Page",
      pairing_th_label: "Description",
      pairing_th_code: "Code",
      pairing_approve: "Approve",
      pairing_refuse: "Refuse",
      pairing_approved: "Access approved",
      pairing_refused: "Request refused",
      pairings_title: "Pages allowed to sign fiscal documents",
      pairing_revoke: "Revoke",
      pairing_revoke_confirm: "Revoke this page's permission to sign fiscal documents? Access will have to be approved again to continue.",
      pairing_revoked: "Permission revoked",
      uplink_badge_connected: "● connected",
      mt_title: "Add terminal manually",
      mt_desc: "A fallback for when the scan didn't find it (mobile operator CGNAT, a tablet hotspot on a non-standard subnet, a separate VLAN). Find the terminal's IP in its admin menu.",
      mt_host_label: "IP / Host",
      mt_host_ph: "10.245.122.201",
      mt_port_label: "Port",
      mt_bank_label: "Bank",
      mt_tab_network: "🌐 Network",
      mt_tab_usb: "🔌 USB",
      mt_usb_desc: "A USB terminal (PrivatBank) on Windows is a virtual COM port. Click Scan, pick the port and register. The terminal must be in PC-USB-ECR mode (enable it via PrivatBank support).",
      mt_usb_scan: "🔍 Scan USB terminals",
      mt_usb_port_label: "COM port",
      mt_usb_baud_label: "Baud",
      mt_usb_no_ports: "— click Scan —",
      mt_usb_none_found: "No COM ports found (install the driver / not Windows)",
      mt_usb_found: "Ports found: {n}",
      mt_usb_pick_port: "Pick a COM port",
      mt_opt_mono: "Monobank (SSI)",
      mt_opt_privat: "PrivatBank (PB)",
      mt_opt_raif: "Raiffeisen (SSI)",
      mt_opt_pivdenny: "Pivdenny (SSI)",
      mt_opt_generic: "Other SSI",
      mt_nickname_label: "Nickname (optional)",
      mt_profile_label: "Merchant profile (optional)",
      btn_keep_awake: "💤 Sleep mode",
      keep_awake_title: "Sleep mode",
      keep_awake_desc: "While on mains power, the Mac does not go to sleep as long as Device Handler runs. The display still turns off and closing the lid still works; on battery the Mac sleeps as usual.",
      keep_awake_status_label: "Status",
      keep_awake_on: "The Mac stays awake on mains power",
      keep_awake_off: "Off: the Mac sleeps per system settings",
      keep_awake_enable: "Enable",
      keep_awake_disable: "Disable",
      mt_nickname_ph: "Bar / Register 1",
      btn_cancel: "Cancel",
      btn_mt_save: "Add",
      btn_add_printer_manual: "➕ Add fiscal printer",
      mp_title: "Add a fiscal printer manually",
      mp_desc: "An Italian Epson RT printer (Fiscal ePOS-Print over HTTP) isn't found by discovery. Add it by IP and fpmate port (usually 80; emulator — 8095).",
      mp_host_label: "IP / Host",
      mp_host_ph: "192.168.1.120",
      mp_port_label: "Port",
      mp_nickname_label: "Nickname (optional)",
      mp_nickname_ph: "RT printer",
      btn_mp_save: "Add",
      toast_printer_added: "Printer added",
      uplink_title: "Remote diagnostics",
      uplink_desc1: "Streams the manager's logs to",
      uplink_desc2: "and lets support run safe diagnostic commands (USB scan, network check, terminal check, connection test). No sensitive data — the api-key is redacted.",
      uplink_status_label: "Connection status",
      uplink_detected_label: "Detected client",
      uplink_hint: "To activate the connection, open your POS app (BarHandler / FitStudio / PetsHandler) in a browser — the manager will detect the tenant from the client domain automatically.",
      btn_close: "Close",
      uplink_disable: "Disable",
      uplink_enable: "Connect",
      logs_title: "Logs",
      printers_title: "Printers",
      terminals_title: "POS terminals",
      th_id: "ID",
      th_name: "Name",
      th_role: "Role",
      th_transport: "Transport",
      th_state: "State",
      th_actions: "Actions",
      th_bank: "Bank",
      th_address: "Address",
      th_default_merchant: "Default merchant",
      loading: "loading…",
      footer: "Polling /health, /devices, /terminal — every 2 seconds.",
      btn_remove: "🗑 Remove",
      not_registered: "— none registered —",
      btn_refresh_address: "📡 Refresh address",
      btn_refresh_address_busy: "Looking for the terminal…",
      duplicate_of: "Duplicate of terminal {id}, added with its serial number. This entry can be removed.",
      toast_address_moved: "Terminal address updated: {from} → {to}",
      toast_address_unchanged: "The terminal answers at its stored address {address}",
      toast_address_not_found: "No terminal with this serial number was found on this computer's network. Check that the terminal is on and connected to the same network.",
      toast_address_no_serial: "The terminal was added by IP address without a serial number, so it cannot be found by serial number. Add the terminal from a scan.",
      toast_address_failed: "Could not refresh the terminal address: {err}",
      toast_address_busy: "The terminal is running a card operation. Refresh its address once it has finished.",
      confirm_remove_printer: "Remove this printer from the registered ones?",
      confirm_remove_terminal: "Remove this terminal from the registered ones?",
      toast_printer_removed: "Printer removed",
      toast_terminal_removed: "Terminal removed",
      toast_remove_failed: "Failed to remove: {err}",
      toast_status_refreshed: "Status refreshed",
      update_available: "A new version v{latest} is available (currently v{current})",
      toast_found_printers: "Printers found: {n}",
      toast_found_terminals: "Terminals found: {n}",
      toast_scan_error: "Scan error: {err}",
      found_printers_title: "Found printers — pick a role and register",
      found_terminals_title: "Found terminals — pick a bank and register",
      fp_role: "Role",
      fp_paper: "Paper",
      fp_label_width: "Width, mm",
      fp_label_height: "Height, mm",
      fp_label_size_invalid: "Enter the label paper size in whole millimetres: width {wmin}–{wmax}, height {hmin}–{hmax}.",
      fp_protocol: "Language",
      proto_auto: "auto",
      ft_nickname: "Nickname",
      btn_register: "✓ Register",
      btn_registering: "Registering…",
      role_receipt: "Receipt",
      role_kitchen: "Kitchen",
      role_label: "Label",
      toast_registered: "Registered ✓ — will sync to the app",
      toast_register_failed: "Failed to register: {err}",
      found_nothing: "Nothing found",
      log_loading: "Loading…",
      log_not_exists: "({path} does not exist yet)",
      log_empty: "(empty)",
      error_prefix: "Error: {err}",
      usb_probe_start: "Running USB diagnostics…",
      toast_enter_host: "Enter IP/host",
      btn_adding: "Adding…",
      toast_terminal_added: "Terminal added",
      btn_starting: "Starting…",
      update_started: "Update started!",
      btn_restarting: "Restarting…",
      btn_wizard_open: "Finish the wizard…",
      update_downloading: "Downloading and verifying the installer. This may take a few minutes.",
      update_downloaded: "The installer is verified and saved. Run it and the manager will update itself.",
      update_error: "Update error: {err}",
      update_no_recover: "The manager didn't come back up after the update. Last log:",
      update_success: "Updated to v{cur} ✓",
      update_not_applied: "The update wasn't applied — the version didn't change (v{cur}). Log:",
      update_still_going: "Update still in progress, last log lines:",
      update_wizard_waiting: "The installer is open — walk through it to apply the update.",
      update_timeout: "The update didn't finish within {s}s. Log:",
      update_wizard_timeout: "The installer wizard was never completed within {s}s — the version didn't change. Log:",
      uplink_connected: "connected",
      uplink_disabled_socket: "disabled by socket",
      uplink_disabled: "disabled",
      uplink_not_detected: "not detected",
      toast_saved: "Saved",
      uplink_no_client: "No client detected — open the POS app first",
      uplink_error: "error: {err}",
      manager_unavailable: "Manager unavailable: {err}",
    },
  };

  let LANG = localStorage.getItem("bhm:lang") || "uk";
  if (LANG !== "uk" && LANG !== "en") LANG = "uk";

  function t(key, vars) {
    const dict = I18N[LANG] || I18N.uk;
    let s = dict[key] !== undefined
      ? dict[key]
      : (I18N.uk[key] !== undefined ? I18N.uk[key] : key);
    if (vars) {
      for (const k in vars) {
        s = s.split("{" + k + "}").join(String(vars[k]));
      }
    }
    return s;
  }

  function localeTag() {
    return LANG === "en" ? "en-GB" : "uk-UA";
  }

  function applyI18n() {
    document.documentElement.lang = LANG;
    document.querySelectorAll("[data-i18n]").forEach((el) => {
      el.textContent = t(el.getAttribute("data-i18n"));
    });
    document.querySelectorAll("[data-i18n-ph]").forEach((el) => {
      el.setAttribute("placeholder", t(el.getAttribute("data-i18n-ph")));
    });
    $("lang-uk").classList.toggle("active", LANG === "uk");
    $("lang-en").classList.toggle("active", LANG === "en");
  }

  function setLang(lang) {
    if (lang !== "uk" && lang !== "en") lang = "uk";
    LANG = lang;
    localStorage.setItem("bhm:lang", lang);
    applyI18n();
    // Re-render dynamic sections that build their text via t().
    refresh();
  }

  // ---- fetch helpers -------------------------------------------------------

  async function api(method, path, withAuth, body) {
    const opts = { method };
    if (withAuth) opts.headers = HEADERS;
    if (body !== undefined) {
      opts.headers = opts.headers || { "Content-Type": "application/json" };
      opts.body = JSON.stringify(body);
    }
    const res = await fetch(path, opts);
    if (!res.ok) throw new Error(await refusalText(res, path));
    return res.json();
  }

  // BH-164 — the server answers refusals written for a PERSON ("a card
  // payment is in progress, try again in a minute"). The text comes from
  // `detail.message`; answers without one keep the "path → status" form.
  async function refusalText(res, path) {
    let detail = null;
    try {
      const body = await res.json();
      detail = body && body.detail;
    } catch (_) {}
    const text = detail && (detail.message || (typeof detail === "string" ? detail : null));
    return text || path + " → " + res.status;
  }

  // PET-1736 — the Windows installer comes from the manager itself, which
  // serves it only after checking it against the signed release manifest.
  // The route needs the API key, so the page fetches it and saves the file.
  async function saveInstaller(path) {
    const res = await fetch(path, { headers: HEADERS });
    if (!res.ok) throw new Error(await refusalText(res, path));
    const blob = await res.blob();
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = "device-handler-setup.exe";
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(a.href), 60000);
  }

  // ---- toast ---------------------------------------------------------------

  let toastTimer = null;
  function showToast(msg, kind = "ok", ms = 4000) {
    const el = $("toast");
    el.textContent = msg;
    el.className = "toast show " + kind;
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { el.className = "toast"; }, ms);
  }

  // ---- rendering -----------------------------------------------------------

  function escHtml(s) {
    return String(s ?? "").replace(/[&<>"']/g, (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])
    );
  }

  function badge(text, kind) {
    return '<span class="badge ' + kind + '">' + escHtml(text) + "</span>";
  }

  // The registered printers by id, from the last /devices answer: a scanned
  // printer that is already registered offers its stored role and paper.
  let registeredPrinters = {};

  function renderPrinters(devices, health) {
    registeredPrinters = {};
    (devices?.printers || []).forEach((reg) => {
      if (reg.descriptor && reg.descriptor.id) registeredPrinters[reg.descriptor.id] = reg;
    });
    const hmap = {};
    (health?.printers || []).forEach((p) => { hmap[p.id] = p; });
    const rows = (devices?.printers || []).map((reg) => {
      const d = reg.descriptor || {};
      const status = (hmap[d.id] || {}).status || "unknown";
      const kind = status === "connected" ? "ok" : (status === "unknown" ? "muted" : "err");
      return "<tr>"
        + "<td class='id'>" + escHtml((d.id || "").slice(0, 12)) + "</td>"
        + "<td>" + escHtml(reg.nickname || d.label || "") + "</td>"
        + "<td>" + escHtml(reg.kind || "") + "</td>"
        + "<td>" + escHtml(d.transport || "") + "</td>"
        + "<td>" + badge(status, kind) + "</td>"
        + "<td><button class='btn btn-danger' onclick=\"removePrinter('" + escHtml(d.id) + "')\">" + escHtml(t("btn_remove")) + "</button></td>"
        + "</tr>";
    });
    $("printers").innerHTML = rows.length
      ? rows.join("")
      : '<tr><td class="empty" colspan="6">' + escHtml(t("not_registered")) + '</td></tr>';
  }

  function renderTerminals(terminals) {
    const rows = (terminals?.terminals || []).map((reg) => {
      const d = reg.descriptor || {};
      const net = d.network || {};
      const addr = net.host
        ? escHtml(net.host) + ":" + escHtml(net.port ?? "?")
        : (d.com && d.com.port ? escHtml(d.com.port) + " (USB)" : escHtml(d.transport || ""));
      // PET-1759 — a serial-less copy of a terminal registered with its
      // serial: said on its own line under the name, never in the button cell.
      const duplicate = reg.duplicate_of
        ? "<div>" + badge(t("duplicate_of", { id: reg.duplicate_of }), "warn") + "</div>"
        : "";
      const busy = refreshingAddress.has(d.id);
      const refreshBtn = net.host && d.serial
        ? "<button class='btn btn-default'" + (busy ? " disabled" : "")
          + " onclick=\"refreshTerminalAddress('" + escHtml(d.id) + "')\">"
          + escHtml(t(busy ? "btn_refresh_address_busy" : "btn_refresh_address")) + "</button> "
        : "";
      return "<tr>"
        + "<td class='id'>" + escHtml((d.id || "").slice(0, 12)) + "</td>"
        + "<td>" + escHtml(reg.nickname || d.label || "") + duplicate + "</td>"
        + "<td>" + escHtml(reg.kind || "") + "</td>"
        + "<td class='id'>" + addr + "</td>"
        + "<td>" + escHtml(reg.default_merchant_id || "—") + "</td>"
        + "<td>" + refreshBtn + "<button class='btn btn-danger' onclick=\"removeTerminal('" + escHtml(d.id) + "')\">" + escHtml(t("btn_remove")) + "</button></td>"
        + "</tr>";
    });
    $("terminals").innerHTML = rows.length
      ? rows.join("")
      : '<tr><td class="empty" colspan="6">' + escHtml(t("not_registered")) + '</td></tr>';
  }

  // ---- unregister + manual refresh ----------------------------------------

  async function removePrinter(id) {
    if (!id || !confirm(t("confirm_remove_printer"))) return;
    try {
      await api("DELETE", "/devices/" + encodeURIComponent(id), true);
      showToast(t("toast_printer_removed"), "ok");
      refresh();
    } catch (e) {
      showToast(t("toast_remove_failed", { err: e.message }), "err");
    }
  }

  // PET-1759 — «Оновити адресу»: the manager looks the terminal up by its
  // serial number and moves the registration, nothing is deleted. The table
  // is redrawn every 2 s, so the in-flight state lives here, not on the button.
  const refreshingAddress = new Set();

  async function refreshTerminalAddress(id) {
    if (!id || refreshingAddress.has(id)) return;
    refreshingAddress.add(id);
    refresh();
    try {
      const res = await api("POST", "/terminal/" + encodeURIComponent(id) + "/refresh-address", true);
      const outcome = res.outcome;
      if (outcome === "moved") {
        showToast(t("toast_address_moved", { from: res.previous_address, to: res.address }), "ok", 6000);
      } else if (outcome === "unchanged") {
        showToast(t("toast_address_unchanged", { address: res.address }), "ok");
      } else if (outcome === "no_serial") {
        showToast(t("toast_address_no_serial"), "err", 8000);
      } else if (outcome === "not_found") {
        showToast(t("toast_address_not_found"), "err", 8000);
      } else if (outcome === "busy") {
        showToast(t("toast_address_busy"), "err", 8000);
      } else {
        showToast(t("toast_address_failed", { err: outcome }), "err");
      }
    } catch (e) {
      showToast(t("toast_address_failed", { err: e.message }), "err");
    } finally {
      refreshingAddress.delete(id);
      refresh();
    }
  }

  async function removeTerminal(id) {
    if (!id || !confirm(t("confirm_remove_terminal"))) return;
    try {
      await api("DELETE", "/terminal/" + encodeURIComponent(id), true);
      showToast(t("toast_terminal_removed"), "ok");
      refresh();
    } catch (e) {
      showToast(t("toast_remove_failed", { err: e.message }), "err");
    }
  }

  async function refreshStatus(btn) {
    if (btn) { btn.disabled = true; }
    try {
      await refresh();
      showToast(t("toast_status_refreshed"), "ok", 1500);
    } finally {
      if (btn) { btn.disabled = false; }
    }
  }

  // ---- version check (the manager's own verified check, every 5 min) -------
  // PET-1736: the manager reads the signed release manifest and reports the
  // result in /version; the page no longer asks GitHub itself.

  async function checkLatestVersion() {
    try {
      const v = await api("GET", "/version", false);
      if (v && v.has_update && v.latest_version) {
        $("update-msg").textContent =
          t("update_available", { latest: v.latest_version, current: v.version });
        $("update-strip").className = "update-strip show";
      } else {
        $("update-strip").className = "update-strip";
      }
    } catch (_) { /* manager briefly unreachable: keep the strip as it is */ }
  }

  // ---- scan ----------------------------------------------------------------

  async function scanPrinters(btn) {
    btn.disabled = true;
    btn.textContent = "…";
    try {
      const res = await api("POST", "/devices/discover", true);
      const found = res.printers || [];
      renderFoundPrinters(found);
      showToast(t("toast_found_printers", { n: found.length }), found.length ? "ok" : "err");
      await refresh();
    } catch (e) {
      showToast(t("toast_scan_error", { err: e.message }), "err");
    } finally {
      btn.disabled = false;
      btn.textContent = t("btn_scan_printers");
    }
  }

  // ---- discovery results (found, not yet registered) -----------------------

  function hideFound(which) {
    $("found-" + which + "-panel").style.display = "none";
  }

  function renderFoundPrinters(list) {
    const tb = $("found-printers");
    if (!list.length) { $("found-printers-panel").style.display = "none"; return; }
    tb.innerHTML = list.map((d) => {
      const id = escHtml(d.id);
      const stored = registeredPrinters[d.id] || {};
      const role = ["receipt", "kitchen", "label"].includes(stored.kind) ? stored.kind : "receipt";
      const roleOpts = [["receipt", t("role_receipt")], ["kitchen", t("role_kitchen")], ["label", t("role_label")]]
        .map(([v, l]) => "<option value='" + v + "'" + (v === role ? " selected" : "") + ">" + escHtml(l) + "</option>").join("");
      return "<tr data-id='" + id + "'>"
        + "<td>" + escHtml(d.label || d.product || d.id) + "</td>"
        + "<td>" + escHtml(d.transport || "") + "</td>"
        + "<td><select class='fp-role' onchange=\"foundRoleChanged(this)\">" + roleOpts + "</select></td>"
        + "<td class='fp-paper-cell'>" + paperCell(role, storedPaper(d.id)) + "</td>"
        // BH-160 — мова, якою говорити з цим залізом. «Авто» = менеджер сам
        // упізнає модель; вибір руками потрібен лише тоді, коли не впізнав.
        // Селектор саме тут, а не в застосунку: менеджер один, а продуктів
        // три, і клієнту треба вміти показати одне місце.
        + "<td><select class='fp-protocol'>"
        + "<option value=''>" + escHtml(t("proto_auto")) + "</option>"
        + "<option value='escpos'>ESC/POS</option>"
        + "<option value='tspl'>TSPL</option>"
        + "<option value='zpl'>ZPL (Zebra)</option>"
        + "<option value='epl'>EPL2 (Zebra)</option>"
        + "</select></td>"
        + "<td><button class='btn btn-update' onclick=\"registerFoundPrinter(this)\">" + escHtml(t("btn_register")) + "</button></td>"
        + "</tr>";
    }).join("");
    $("found-printers-panel").style.display = "";
  }

  // A label printer prints on the paper it is registered with: the operator
  // enters the loaded roll's width and height in whole millimetres.
  const LABEL_WIDTH_MM = [__LABEL_WIDTH_MIN__, __LABEL_WIDTH_MAX__];
  const LABEL_HEIGHT_MM = [__LABEL_HEIGHT_MIN__, __LABEL_HEIGHT_MAX__];
  // The common receipt rolls, the server's RECEIPT_PAPER_WIDTHS_MM. Any
  // whole width in LABEL_WIDTH_MM is legal on every role.
  const RECEIPT_PAPER_MM = [__RECEIPT_PAPER_MM__];

  function mmInput(cls, title, range, value) {
    return "<input type='number' class='" + cls + "' min='" + range[0] + "' max='" + range[1]
      + "' step='1' value='" + value + "' title='" + escHtml(title) + "' aria-label='" + escHtml(title)
      + "' style='width:5em'>";
  }

  // The paper a registered printer has stored, else none.
  function storedPaper(id) {
    const reg = registeredPrinters[id];
    if (!reg) return {};
    return { width: reg.paper_width, height: reg.label_height };
  }

  // The receipt paper options: the common rolls plus a stored width that is
  // none of them, so saving the row keeps the width the printer has.
  function receiptPaperOptions(storedWidth) {
    const widths = RECEIPT_PAPER_MM.slice();
    if (Number.isInteger(storedWidth) && !widths.includes(storedWidth)) widths.push(storedWidth);
    const chosen = widths.includes(storedWidth) ? storedWidth : widths[0];
    return widths.map((mm) => ({ mm, selected: mm === chosen }));
  }

  function paperCell(role, stored) {
    const paper = stored || {};
    if (role === "label") {
      return mmInput("fp-label-width", t("fp_label_width"), LABEL_WIDTH_MM, paper.width || 58)
        + " × " + mmInput("fp-label-height", t("fp_label_height"), LABEL_HEIGHT_MM, paper.height || 40);
    }
    return "<select class='fp-paper'>"
      + receiptPaperOptions(paper.width).map((o) =>
        "<option value='" + o.mm + "'" + (o.selected ? " selected" : "") + ">" + o.mm + "</option>").join("")
      + "</select>";
  }

  function foundRoleChanged(sel) {
    const tr = sel.closest("tr");
    tr.querySelector(".fp-paper-cell").innerHTML = paperCell(sel.value, storedPaper(tr.getAttribute("data-id")));
  }

  // A whole number of millimetres inside the range, else null.
  function wholeMm(raw, range) {
    const text = String(raw).trim();
    if (!/^[0-9]+$/.test(text)) return null;
    const mm = Number(text);
    return mm >= range[0] && mm <= range[1] ? mm : null;
  }

  async function registerFoundPrinter(btn) {
    const tr = btn.closest("tr");
    const id = tr.getAttribute("data-id");
    const kind = tr.querySelector(".fp-role").value;
    const paperSel = tr.querySelector(".fp-paper");
    const protocol = tr.querySelector(".fp-protocol").value;
    let labelPaper = null;
    if (kind === "label") {
      labelPaper = {
        paper_width: wholeMm(tr.querySelector(".fp-label-width").value, LABEL_WIDTH_MM),
        label_height: wholeMm(tr.querySelector(".fp-label-height").value, LABEL_HEIGHT_MM),
      };
      if (labelPaper.paper_width === null || labelPaper.label_height === null) {
        showToast(t("fp_label_size_invalid", {
          wmin: LABEL_WIDTH_MM[0], wmax: LABEL_WIDTH_MM[1],
          hmin: LABEL_HEIGHT_MM[0], hmax: LABEL_HEIGHT_MM[1],
        }), "err");
        return;
      }
    }
    btn.disabled = true;
    btn.textContent = t("btn_registering");
    try {
      const body = { id, kind };
      if (paperSel) body.paper_width = Number(paperSel.value);
      if (labelPaper) Object.assign(body, labelPaper);
      // Порожнє значення означає «авто» — не шлемо поле взагалі, щоб сервер
      // узяв його з таблиці моделей, а не отримав порожній рядок як вибір.
      if (protocol) body.protocol = protocol;
      await api("POST", "/devices/register", true, body);
      showToast(t("toast_registered"), "ok");
      tr.remove();
      if (!$("found-printers").children.length) $("found-printers-panel").style.display = "none";
      await refresh();
    } catch (e) {
      showToast(t("toast_register_failed", { err: e.message }), "err");
      btn.disabled = false;
      btn.textContent = t("btn_register");
    }
  }

  function renderFoundTerminals(list) {
    const tb = $("found-terminals");
    if (!list.length) { $("found-terminals-panel").style.display = "none"; return; }
    tb.innerHTML = list.map((d) => {
      const id = escHtml(d.id);
      const net = d.network || {};
      const addr = net.host
        ? escHtml(net.host) + ":" + escHtml(net.port ?? "?")
        : (d.com && d.com.port ? escHtml(d.com.port) + " (USB)" : escHtml(d.transport || ""));
      const opts = BANK_KINDS.map(([v, l]) =>
        "<option value='" + v + "'" + (v === d.kind ? " selected" : "") + ">" + escHtml(l) + "</option>").join("");
      return "<tr data-id='" + id + "'>"
        + "<td>" + escHtml(d.label || d.model || d.id) + "</td>"
        + "<td class='id'>" + addr + "</td>"
        + "<td><select class='ft-kind'>" + opts + "</select></td>"
        + "<td><input class='ft-nick' type='text' placeholder='" + escHtml(t("ft_nickname")) + "' style='padding:4px 8px; border-radius:6px; border:1px solid var(--border); background:var(--bg); color:var(--text); width:120px;' /></td>"
        + "<td><button class='btn btn-update' onclick=\"registerFoundTerminal(this)\">" + escHtml(t("btn_register")) + "</button></td>"
        + "</tr>";
    }).join("");
    $("found-terminals-panel").style.display = "";
  }

  async function registerFoundTerminal(btn) {
    const tr = btn.closest("tr");
    const id = tr.getAttribute("data-id");
    const kind = tr.querySelector(".ft-kind").value;
    const nickname = tr.querySelector(".ft-nick").value.trim() || null;
    btn.disabled = true;
    btn.textContent = t("btn_registering");
    try {
      await api("POST", "/terminal/register", true, { id, kind, nickname });
      showToast(t("toast_registered"), "ok");
      tr.remove();
      if (!$("found-terminals").children.length) $("found-terminals-panel").style.display = "none";
      await refresh();
    } catch (e) {
      showToast(t("toast_register_failed", { err: e.message }), "err");
      btn.disabled = false;
      btn.textContent = t("btn_register");
    }
  }

  // ---- logs panel ----------------------------------------------------------

  let currentLog = "bhm";

  function openLogs() {
    $("logs-panel").style.display = "block";
    loadLog(currentLog);
  }

  function closeLogs() {
    $("logs-panel").style.display = "none";
  }

  async function loadLog(source, btn) {
    currentLog = source;
    $("log-content").textContent = t("log_loading");
    try {
      const res = await api("GET", "/system/logs?source=" + source + "&tail=500", true);
      if (!res.exists) {
        $("log-content").textContent = t("log_not_exists", { path: res.path });
        return;
      }
      const lines = res.lines || [];
      $("log-content").textContent = lines.length
        ? lines.join("\n")
        : t("log_empty");
      const el = $("log-content");
      el.scrollTop = el.scrollHeight;
    } catch (e) {
      $("log-content").textContent = t("error_prefix", { err: e.message || e });
    }
  }

  function refreshLog() {
    loadLog(currentLog);
  }

  async function runUsbProbe() {
    $("logs-panel").style.display = "block";
    $("log-content").textContent = t("usb_probe_start");
    try {
      const res = await api("POST", "/system/usb-probe", true);
      const out = res.stdout || "";
      const err = res.stderr || "";
      $("log-content").textContent =
        out + (err ? "\n--- stderr ---\n" + err : "");
    } catch (e) {
      $("log-content").textContent = t("error_prefix", { err: e.message || e });
    }
  }

  async function scanTerminals(btn) {
    btn.disabled = true;
    btn.textContent = "…";
    try {
      const res = await api("POST", "/terminal/discover", true);
      const found = res.terminals || [];
      renderFoundTerminals(found);
      showToast(t("toast_found_terminals", { n: found.length }), found.length ? "ok" : "err");
      await refresh();
    } catch (e) {
      showToast(t("toast_scan_error", { err: e.message }), "err");
    } finally {
      btn.disabled = false;
      btn.textContent = t("btn_scan_terminals");
    }
  }

  // ---- manual terminal modal ----------------------------------------------

  function openManualTerminalModal() {
    $("manual-terminal-modal").style.display = "flex";
    $("mt-host").value = "";
    $("mt-port").value = "3000";
    $("mt-kind").value = "mono_pos";
    $("mt-nickname").value = "";
    $("mt-profile").value = "";
    mtKindChanged();
    mtTab("network");
  }

  function closeManualTerminalModal() {
    $("manual-terminal-modal").style.display = "none";
  }

  function mtTab(name) {
    const net = name === "network";
    $("mt-tab-network").style.display = net ? "" : "none";
    $("mt-tab-usb").style.display = net ? "none" : "";
    $("mt-tabbtn-network").classList.toggle("btn-update", net);
    $("mt-tabbtn-usb").classList.toggle("btn-update", !net);
  }

  // ---- USB (serial/COM) terminal — PrivatBank over USB ---------------------

  async function scanSerialPorts(btn) {
    btn.disabled = true;
    btn.textContent = "…";
    try {
      const res = await api("POST", "/terminal/serial-scan", true);
      const ports = res.ports || [];
      const sel = $("mt-serial-port");
      if (!ports.length) {
        sel.innerHTML = '<option value="">' + escHtml(t("mt_usb_none_found")) + "</option>";
        showToast(t("mt_usb_none_found"), "err");
      } else {
        sel.innerHTML = ports.map((p) => {
          const port = (p.com && p.com.port) || "";
          const label = p.label || port;
          return '<option value="' + escHtml(port) + '">' + escHtml(label) + "</option>";
        }).join("");
        showToast(t("mt_usb_found", { n: ports.length }), "ok");
      }
    } catch (e) {
      showToast(t("toast_scan_error", { err: e.message }), "err");
    } finally {
      btn.disabled = false;
      btn.textContent = t("mt_usb_scan");
    }
  }

  async function saveSerialTerminal() {
    const port = $("mt-serial-port").value;
    const baudrate = Number($("mt-serial-baud").value) || 115200;
    const kind = $("mt-serial-kind").value;
    const nickname = $("mt-serial-nick").value.trim() || null;
    if (!port) {
      showToast(t("mt_usb_pick_port"), "err");
      return;
    }
    const btn = $("mt-serial-save");
    btn.disabled = true;
    btn.textContent = t("btn_adding");
    try {
      await api("POST", "/terminal/register-serial", true, {
        port, baudrate, kind, nickname,
      });
      showToast(t("toast_terminal_added"), "ok");
      closeManualTerminalModal();
      await refresh();
    } catch (e) {
      showToast(t("error_prefix", { err: e.message || e }), "err");
    } finally {
      btn.disabled = false;
      btn.textContent = t("btn_mt_save");
    }
  }

  async function saveManualTerminal() {
    const host = $("mt-host").value.trim();
    const port = Number($("mt-port").value) || 3000;
    const kind = $("mt-kind").value;
    const nickname = $("mt-nickname").value.trim() || null;
    const default_merchant_id = PROFILE_KINDS.includes(kind)
      ? ($("mt-profile").value.trim() || null) : null;
    if (!host) {
      showToast(t("toast_enter_host"), "err");
      return;
    }
    const btn = $("mt-save");
    btn.disabled = true;
    btn.textContent = t("btn_adding");
    try {
      await api("POST", "/terminal/register-manual", true, {
        host, port, kind, nickname, default_merchant_id,
      });
      showToast(t("toast_terminal_added"), "ok");
      closeManualTerminalModal();
      await refresh();
    } catch (e) {
      showToast(t("error_prefix", { err: e.message || e }), "err");
    } finally {
      btn.disabled = false;
      btn.textContent = t("btn_mt_save");
    }
  }

  // ---- manual fiscal printer (Italy RT / fpmate) ---------------------------

  function openManualPrinterModal() {
    $("manual-printer-modal").style.display = "flex";
    $("mp-host").value = "";
    $("mp-port").value = "80";
    $("mp-nickname").value = "";
  }

  function closeManualPrinterModal() {
    $("manual-printer-modal").style.display = "none";
  }

  async function saveManualPrinter() {
    const host = $("mp-host").value.trim();
    const port = Number($("mp-port").value) || 80;
    const nickname = $("mp-nickname").value.trim() || null;
    if (!host) {
      showToast(t("toast_enter_host"), "err");
      return;
    }
    const btn = $("mp-save");
    btn.disabled = true;
    btn.textContent = t("btn_adding");
    try {
      await api("POST", "/devices/register-manual", true, {
        host, port, kind: "fiscal_it", nickname, paper_width: 80,
      });
      showToast(t("toast_printer_added"), "ok");
      closeManualPrinterModal();
      await refresh();
    } catch (e) {
      showToast(t("error_prefix", { err: e.message || e }), "err");
    } finally {
      btn.disabled = false;
      btn.textContent = t("btn_mp_save");
    }
  }

  // ---- uninstall (лише встановлений мак-застосунок) ------------------------

  // Кнопку показуємо після того, як сервер підтвердив, що це саме
  // мак-застосунок. Питаємо двічі й окремо: спершу про сам менеджер, потім про
  // налаштування з переліком пристроїв — це різні втрати, і зносити друге
  // разом із першим молча не можна.
  async function refreshUninstallButton() {
    try {
      const v = await api("GET", "/version", false);
      if (v && v.mac_app_install) $("btn-uninstall").style.display = "";
    } catch (_) {}
  }

  async function doUninstall() {
    if (!confirm(t("uninstall_confirm"))) return;
    const purge = confirm(t("uninstall_purge"));
    const btn = $("btn-uninstall");
    btn.disabled = true;
    try {
      const res = await api("POST", "/system/uninstall?purge_data=" + (purge ? "true" : "false"), true);
      showToast(res.message || t("uninstall_started"), "ok", 15000);
    } catch (e) {
      showToast(t("uninstall_error", { err: e.message }), "err");
      btn.disabled = false;
    }
  }

  // ---- update --------------------------------------------------------------

  async function doUpdate() {
    const btn = $("btn-update");
    btn.disabled = true;
    btn.textContent = t("btn_starting");
    // Remember what we're updating FROM so we can tell a real update
    // (version changed) from a silent no-op (came back on the same
    // version — failed download, port conflict, never restarted).
    let beforeVer = null;
    try {
      const v = await api("GET", "/version", false);
      beforeVer = v.version || null;
    } catch (_) {}
    try {
      // PET-1117 — ALWAYS ask the manager first: it is there that an update
      // is refused while a card payment is in flight (BH-164). The page used to
      // take the Windows installer's address from /version and skip this call,
      // and the address never came (it was served at /system/version), so on
      // Windows the button downloaded nothing and waited for a wizard.
      const res = await api("POST", "/system/update", true);
      // BH-176 — on Windows the person runs the installer: the manager starts
      // nothing there and answers with the address of the verified file.
      if (res.download_url) {
        showToast(t("update_downloading"), "ok", 12000);
        await saveInstaller(res.download_url);
        showToast(t("update_downloaded"), "ok", 12000);
        btn.disabled = false;
        btn.textContent = t("btn_update");
        return;
      }
      showToast(res.message || t("update_started"), "ok", 10000);
      // `interactive` = менеджер лише ВІДКРИВ інсталятор (мак-застосунок,
      // вінда-збірка). Доти й кнопка, і дедлайн брехали: «Перезапуск…» і
      // 5 хвилин на те, що насправді чекає на людину з майстром.
      btn.textContent = t(res.interactive ? "btn_wizard_open" : "btn_restarting");
      watchUpdate(beforeVer, !!res.interactive);
    } catch (e) {
      showToast(t("update_error", { err: e.message }), "err");
      btn.disabled = false;
      btn.textContent = t("btn_update");
    }
  }

  // Watch the update through to a verdict instead of spinning forever.
  // Outcomes:
  //   • version changed         → success, reset the button
  //   • came back same version  → no-op, surface update.log so the
  //                               operator sees WHY (download failed,
  //                               old process still holding the port…)
  //   • never recovered in time → timeout, surface update.log
  async function watchUpdate(beforeVer, interactive) {
    const POLL_MS = 3000;
    // 5 хв. Було 2.5 — і це замало для Android: там інсталятор сам чекає до
    // 30 с на підняття плюс до 120 с на потрібну версію, а перед тим ще ставить
    // залежності (rust-збірки — це хвилини). Знайдено ревʼю: успішне, але
    // повільне оновлення на планшеті встигало впасти в «менеджер не піднявся»,
    // хоча скрипт у цей момент спокійно доробляв.
    // Там, де відкрився майстер, годинник іде не по установці, а по людині:
    // знайти вікно, натиснути «Виконати в будь-якому разі» в SmartScreen,
    // пройти кроки. 5 хвилин на це — саме той фальшивий провал, через який
    // успішне оновлення виглядало як зламане. Дедлайн лишається, бо без нього
    // кнопка крутилась би вічно, але 20 хвилин — це вже справді «не пройшли».
    const DEADLINE_MS = interactive ? 1200000 : 300000;
    const started = Date.now();
    let sawDown = false;              // did the manager actually restart?
    let progressShown = false;

    const finishFail = async (headline) => {
      let last = "";
      try {
        const log = await api("GET", "/system/update-log?tail=30", true);
        last = (log.lines || []).slice(-8).join("\n");
      } catch (_) {}
      showToast(headline + (last ? "\n\n" + last : ""), "err", 20000);
      const btn = $("btn-update");
      btn.disabled = false;
      btn.textContent = t("btn_update");
    };

    const tick = async () => {
      const elapsed = Date.now() - started;
      let cur = null;
      try {
        const v = await api("GET", "/version", false);
        cur = v.version || null;
      } catch (_) {
        // /version throws while the manager is restarting — that's the
        // expected mid-update dip, not a failure.
        sawDown = true;
        if (elapsed < DEADLINE_MS) return setTimeout(tick, POLL_MS);
        return finishFail(t("update_no_recover"));
      }
      // Reachable again.
      if (cur && beforeVer && cur !== beforeVer) {
        showToast(t("update_success", { cur: cur }), "ok", 8000);
        const btn = $("btn-update");
        btn.disabled = false;
        btn.textContent = t("btn_update");
        return;
      }
      // Still on the old version. If it already bounced and came back
      // unchanged, the update didn't take — report now. Otherwise keep
      // waiting (the restart may not have happened yet).
      if (sawDown && cur && beforeVer && cur === beforeVer) {
        return finishFail(t("update_not_applied", { cur: cur }));
      }
      if (elapsed > 60000 && !progressShown) {
        progressShown = true;
        if (interactive) {
          // Лог тут нічого не додасть — у ньому «installer opened» і все.
          // Людині треба сказати, що чекають саме на неї.
          showToast(t("update_wizard_waiting"), "ok", 15000);
        } else {
          try {
            const log = await api("GET", "/system/update-log?tail=30", true);
            const last = (log.lines || []).slice(-6).join("\n");
            showToast(t("update_still_going") + "\n" + last, "ok", 15000);
          } catch (_) {}
        }
      }
      if (elapsed < DEADLINE_MS) return setTimeout(tick, POLL_MS);
      return finishFail(t(interactive ? "update_wizard_timeout" : "update_timeout",
                         { s: Math.round(DEADLINE_MS / 1000) }));
    };
    setTimeout(tick, POLL_MS);
  }

  // ---- offline mode (PET-972) ---------------------------------------------

  /* FC-798 — the products whose till this manager can run, in the order the
     product list shows them. Petshandler first: with it alone the window
     looks exactly as it always did. */
  const OFFLINE_PRODUCTS = [
    { id: "petshandler", title: "Petshandler" },
    { id: "fitstudiocrm", title: "FitStudioCRM" },
  ];
  /* The products shown: the app offers the mode, or it is already on here. */
  let offlineShown = [];
  let offlineProduct = "petshandler";

  /* The product-specific text when there is one, the shared text otherwise. */
  function offlineKey(base, product) {
    const own = base + "_" + product;
    const dict = I18N[LANG] || I18N.uk;
    return product !== "petshandler" && dict[own] !== undefined ? own : base;
  }

  async function refreshOfflineButton() {
    const shown = [];
    for (const p of OFFLINE_PRODUCTS) {
      try {
        const st = await api("GET", "/offline/status?product=" + p.id, true);
        /* Only when the client app offers offline mode (it is off on
           Petshandler's production for now), or when it is already on here and
           has to stay reachable to be looked at or switched off. */
        if (st && st.available && (st.offered || st.activated)) shown.push(p.id);
      } catch (_) {}
    }
    offlineShown = shown;
    $("btn-offline").style.display = shown.length ? "" : "none";
  }

  function switchOfflineProduct(product) {
    offlineProduct = product;
    openOfflineModal();
  }

  async function openOfflineModal() {
    if (offlineShown.length && !offlineShown.includes(offlineProduct)) offlineProduct = offlineShown[0];
    $("offline-modal").style.display = "flex";
    const pick = $("offline-product");
    pick.innerHTML = "";
    for (const p of OFFLINE_PRODUCTS) {
      if (!offlineShown.includes(p.id)) continue;
      const opt = document.createElement("option");
      opt.value = p.id;
      opt.textContent = p.title;
      opt.selected = p.id === offlineProduct;
      pick.appendChild(opt);
    }
    $("offline-product-row").style.display = offlineShown.length > 1 ? "" : "none";
    $("offline-desc").setAttribute("data-i18n", offlineKey("offline_desc", offlineProduct));
    $("offline-desc").textContent = t(offlineKey("offline_desc", offlineProduct));
    $("offline-hint").setAttribute("data-i18n", offlineKey("offline_hint", offlineProduct));
    $("offline-hint").textContent = t(offlineKey("offline_hint", offlineProduct));
    /* PET-1055 — hidden before anything is asked. A link left over from the
       time the window was open last would point at a till we have no word
       about now, and the failure below never touches it. */
    $("offline-open").style.display = "none";
    $("offline-sync").style.display = "none";
    try {
      const st = await api("GET", "/offline/status?product=" + offlineProduct, true);
      const svc = st.service || {};
      const on = !!st.activated;
      let status;
      if (!on) status = "<span class='muted'>" + escHtml(t("offline_off")) + "</span>";
      else if (svc.needsPairing) status = "<span class='err-text'>" + escHtml(t(offlineKey("offline_needs_pairing", offlineProduct))) + "</span>";
      else if (svc.needsUpdate) status = "<span class='err-text'>" + escHtml(t("offline_needs_update")) + "</span>";
      else if (svc.running) status = "<span class='ok-text'>" + escHtml(t("offline_on")) + "</span>";
      else status = "<span class='err-text'>" + escHtml(t("offline_on_stopped", { err: svc.lastError || "—" })) + "</span>";
      $("offline-status").innerHTML = status;
      $("offline-shop").textContent = on ? (st.shopName || st.appid || "—") : "—";
      $("offline-data").textContent = svc.dataAsOf ? new Date(svc.dataAsOf).toLocaleString(localeTag()) : "—";
      /* FC-845 — the row counts OPERATIONS. `queued` is the gate the update
         and the switch-off ask and carries a fiscal state the till could not
         read with it, so it would show one operation more than there are; a
         till too old to send the operations count leaves the gate as the only
         number there is. */
      const queuedOps = svc.queuedOperations != null ? svc.queuedOperations : svc.queued;
      $("offline-queue").textContent = on && queuedOps != null ? String(queuedOps) : "—";
      $("offline-shop-row").style.display = on ? "" : "none";
      $("offline-data-row").style.display = on ? "" : "none";
      $("offline-queue-row").style.display = on ? "" : "none";
      /* FC-798 — a till numbered among the shop's computers says its number. */
      const numbered = on && st.deviceNumber != null;
      $("offline-number").textContent = numbered ? String(st.deviceNumber) : "—";
      $("offline-number-row").style.display = numbered ? "" : "none";
      $("offline-hint").style.display = on ? "none" : "";
      $("offline-disable").style.display = on ? "" : "none";
      $("offline-disable").disabled = false;
      /* PET-1055 — only while the service answers: a link to a port nothing
         is listening on would open a browser error, which reads as «the
         till is broken» rather than «it is not running». */
      const open = $("offline-open");
      open.href = "http://127.0.0.1:" + (svc.port || 9898) + "/";
      open.style.display = on && svc.running ? "" : "none";
      /* FC-798 — FitStudioCRM's till is synchronised from here too;
         Petshandler's has its button in the app. */
      $("offline-sync").style.display = on && svc.running && offlineProduct !== "petshandler" ? "" : "none";
      $("offline-sync").disabled = false;
      await renderOfflinePairings();
    } catch (e) {
      $("offline-status").innerHTML = "<span class='err-text'>" + escHtml(t("error_prefix", { err: e.message })) + "</span>";
    }
  }

  // ---- fiscal signing pairings (PET-1728) -----------------------------------

  const PRODUCT_TITLES = { petshandler: "Petshandler", fitstudiocrm: "FitStudioCRM" };

  /* Polled with every refresh; the panel shows only while a request waits.
     POST, not GET: a browser always sends Origin on a POST, and these routes
     answer the manager's own page only. */
  async function refreshPairingRequests() {
    let rows = [];
    try { rows = (await api("POST", "/offline/pairing-requests", true)).requests || []; } catch (_) {}
    $("pairing-panel").style.display = rows.length ? "" : "none";
    $("pairing-requests").innerHTML = rows.map((r) =>
      "<tr><td>" + escHtml(r.origin) + "</td><td>" + escHtml(PRODUCT_TITLES[r.product] || r.product) +
      "</td><td>" + escHtml(r.label || "—") + "</td><td><code>" + escHtml(r.code) + "</code></td><td>" +
      "<button class='btn btn-update' onclick='decidePairing(" + JSON.stringify(r.id) + ", true)'>" + escHtml(t("pairing_approve")) + "</button> " +
      "<button class='btn btn-default' onclick='decidePairing(" + JSON.stringify(r.id) + ", false)'>" + escHtml(t("pairing_refuse")) + "</button>" +
      "</td></tr>"
    ).join("");
  }

  async function decidePairing(id, approve) {
    try {
      await api("POST", "/offline/pairing/" + encodeURIComponent(id) + (approve ? "/approve" : "/refuse"), true);
      showToast(t(approve ? "pairing_approved" : "pairing_refused"), "ok", 5000);
    } catch (e) {
      showToast(t("error_prefix", { err: e.message }), "err", 8000);
    }
    await refreshPairingRequests();
  }

  async function renderOfflinePairings() {
    let rows = [];
    try { rows = (await api("POST", "/offline/pairings", true)).pairings || []; } catch (_) {}
    rows = rows.filter((p) => p.product === offlineProduct);
    $("offline-pairings-block").style.display = rows.length ? "" : "none";
    $("offline-pairings").innerHTML = rows.map((p) =>
      "<tr><td>" + escHtml(p.origin) + "</td><td>" + escHtml(p.label || "—") + "</td><td>" +
      "<button class='btn btn-default' onclick='revokePairing(" + JSON.stringify(p.id) + ")'>" + escHtml(t("pairing_revoke")) + "</button>" +
      "</td></tr>"
    ).join("");
  }

  async function revokePairing(id) {
    if (!confirm(t("pairing_revoke_confirm"))) return;
    try {
      await api("DELETE", "/offline/pairings/" + encodeURIComponent(id), true);
      showToast(t("pairing_revoked"), "ok", 5000);
    } catch (e) {
      showToast(t("error_prefix", { err: e.message }), "err", 8000);
    }
    await renderOfflinePairings();
  }

  function closeOfflineModal() {
    $("offline-modal").style.display = "none";
  }

  async function syncOffline() {
    $("offline-sync").disabled = true;
    try {
      const r = await api("POST", "/offline/sync?product=" + offlineProduct, true);
      if (r.failed || r.needsPairing) showToast(t("offline_sync_failed"), "err", 8000);
      else {
        /* The same count of operations as the row above, for the same reason. */
        const left = r.queuedOperations != null ? r.queuedOperations : r.queued;
        showToast(t("offline_synced", { n: left != null ? left : "—" }), "ok", 5000);
      }
      await openOfflineModal();
    } catch (e) {
      showToast(t("error_prefix", { err: e.message }), "err", 8000);
      $("offline-sync").disabled = false;
    }
  }

  async function disableOffline() {
    if (!confirm(t("offline_disable_confirm"))) return;
    $("offline-disable").disabled = true;
    try {
      await api("POST", "/offline/deactivate?product=" + offlineProduct, true);
      showToast(t("offline_disabled"), "ok", 5000);
      await openOfflineModal();
    } catch (e) {
      // The server's own words: e.g. how many operations still wait.
      showToast(t("error_prefix", { err: e.message }), "err", 8000);
      $("offline-disable").disabled = false;
    }
  }

  // ---- uplink modal --------------------------------------------------------

  async function openUplinkModal() {
    $("uplink-modal").style.display = "flex";
    try {
      const cur = await api("GET", "/system/uplink", true);
      if (cur.connected) {
        // Connected mode — minimal: status + tenant + one button to disconnect.
        $("uplink-status").innerHTML = "<span class='ok-text'>" + escHtml(t("uplink_connected")) + "</span>";
        $("uplink-detected").innerHTML = "<span class='ok-text'>" + escHtml(cur.tenant || "—") + "</span>";
        $("uplink-hint").style.display = "none";
        $("uplink-enable").style.display = "none";
        $("uplink-disable").style.display = "";
        $("uplink-disable").textContent = t("uplink_disable");
      } else {
        // Disconnected mode — allow connect if tenant detected.
        $("uplink-status").innerHTML = cur.enabled
          ? "<span class='err-text'>" + escHtml(t("uplink_disabled_socket")) + "</span>"
          : "<span class='muted'>" + escHtml(t("uplink_disabled")) + "</span>";
        const tenantToShow = cur.tenant || cur.detected_tenant;
        if (tenantToShow) {
          $("uplink-detected").innerHTML = "<span class='ok-text'>" + escHtml(tenantToShow) + "</span>";
          $("uplink-hint").style.display = "none";
          $("uplink-enable").disabled = false;
        } else {
          $("uplink-detected").innerHTML = "<span class='err-text'>" + escHtml(t("uplink_not_detected")) + "</span>";
          $("uplink-hint").style.display = "";
          $("uplink-enable").disabled = true;
        }
        $("uplink-enable").style.display = "";
        $("uplink-enable").textContent = t("uplink_enable");
        $("uplink-disable").style.display = "none";
      }
    } catch (e) {
      $("uplink-status").innerHTML = "<span class='err-text'>" + escHtml(t("uplink_error", { err: e.message })) + "</span>";
    }
  }

  function closeUplinkModal() {
    $("uplink-modal").style.display = "none";
  }

  async function saveUplink(enabled) {
    $("uplink-enable").disabled = true;
    $("uplink-disable").disabled = true;
    try {
      const res = await api("POST", "/system/uplink", true, { enabled });
      showToast(res.message || t("toast_saved"), "ok", 6000);
      closeUplinkModal();
      // Manager is about to SIGTERM itself; the next /health poll will
      // fail, the error banner will appear, then once the service
      // manager respawns it'll come back and the modal will reflect
      // the new state.
    } catch (e) {
      // FastAPI wraps the 400 in `{detail: "..."}` — pull it out for a
      // readable error toast.
      let msg = e.message || String(e);
      try {
        const m = msg.match(/→ (\d+)/);
        if (m && m[1] === "400") msg = t("uplink_no_client");
      } catch (_) {}
      showToast(t("error_prefix", { err: msg }), "err");
    } finally {
      $("uplink-enable").disabled = false;
      $("uplink-disable").disabled = false;
    }
  }

  // ---- keep awake (macOS) ---------------------------------------------------

  async function refreshKeepAwakeButton() {
    try {
      const s = await api("GET", "/system/keep-awake", true);
      if (s && s.supported) $("btn-keep-awake").style.display = "";
    } catch (_) {}
  }

  async function openKeepAwakeModal() {
    $("keep-awake-modal").style.display = "flex";
    try {
      const s = await api("GET", "/system/keep-awake", true);
      $("keep-awake-status").textContent = t(s.enabled ? "keep_awake_on" : "keep_awake_off");
      $("keep-awake-enable").style.display = s.enabled ? "none" : "";
      $("keep-awake-disable").style.display = s.enabled ? "" : "none";
    } catch (e) {
      $("keep-awake-status").textContent = t("error_prefix", { err: e.message || e });
    }
  }

  function closeKeepAwakeModal() {
    $("keep-awake-modal").style.display = "none";
  }

  async function saveKeepAwake(enabled) {
    try {
      await api("POST", "/system/keep-awake", true, { enabled });
      showToast(t("toast_saved"), "ok");
      closeKeepAwakeModal();
    } catch (e) {
      showToast(t("error_prefix", { err: e.message || e }), "err");
    }
  }

  // ---- main poll loop ------------------------------------------------------

  async function refresh() {
    try {
      const health = await api("GET", "/health", false);
      const ver = health.version || "?";
      $("version").textContent = "v" + ver;
      if (currentVersion !== ver) {
        currentVersion = ver;
        checkLatestVersion();
      }
      let devices, terminals, uplink;
      try { devices = await api("GET", "/devices", true); } catch (_) { devices = null; }
      try { terminals = await api("GET", "/terminal", true); } catch (_) { terminals = null; }
      try { uplink = await api("GET", "/system/uplink", true); } catch (_) { uplink = null; }
      renderPrinters(devices, health);
      renderTerminals(terminals);
      $("uplink-badge").style.display = (uplink && uplink.connected) ? "" : "none";
      $("updated").textContent = new Date().toLocaleTimeString(localeTag());
      refreshUninstallButton();
      refreshKeepAwakeButton();
      refreshOfflineButton();
      refreshPairingRequests();
      $("status-dot").className = "dot ok";
      $("error-banner").className = "error-banner";
    } catch (e) {
      $("status-dot").className = "dot err";
      $("error-banner").className = "error-banner show";
      $("error-banner").textContent = t("manager_unavailable", { err: e.message || e });
    }
  }

  applyI18n();
  refresh();
  setInterval(refresh, 2000);
  // Version check every 5 minutes after the first (triggered inside refresh on ver change).
  setInterval(checkLatestVersion, 5 * 60 * 1000);
</script>
</body>
</html>
"""


@router.get("/", response_class=HTMLResponse, include_in_schema=False)
async def dashboard(_request: Request) -> HTMLResponse:
    body = (
        _HTML_TEMPLATE.replace("__API_KEY__", DEFAULT_API_KEY)
        .replace("__LABEL_WIDTH_MIN__", str(LABEL_WIDTH_MM_RANGE[0]))
        .replace("__LABEL_WIDTH_MAX__", str(LABEL_WIDTH_MM_RANGE[1]))
        .replace("__LABEL_HEIGHT_MIN__", str(LABEL_HEIGHT_MM_RANGE[0]))
        .replace("__LABEL_HEIGHT_MAX__", str(LABEL_HEIGHT_MM_RANGE[1]))
        .replace("__RECEIPT_PAPER_MM__", ", ".join(str(mm) for mm in RECEIPT_PAPER_WIDTHS_MM))
    )
    # PET-1728 — fiscal signing is approved on this page, so no other page may
    # show it inside a frame and steer a click onto «Підтвердити».
    return HTMLResponse(body, headers=FRAME_REFUSAL)
