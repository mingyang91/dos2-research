(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const els = {
    transportBadge: $("transportBadge"), transportLabel: $("transportLabel"), refreshButton: $("refreshButton"),
    sessionSelect: $("sessionSelect"), sessionHint: $("sessionHint"), sourceNav: $("sourceNav"),
    sourceSection: $("sourceSection"),
    sourceCount: $("sourceCount"), sidebarEmpty: $("sidebarEmpty"), modeCard: $("modeCard"),
    modeLabel: $("modeLabel"), modeDetail: $("modeDetail"), gameStatus: $("gameStatus"),
    viewEyebrow: $("viewEyebrow"), viewTitle: $("viewTitle"), viewDescription: $("viewDescription"),
    recordedAt: $("recordedAt"), contentArea: $("contentArea"), buildStamp: $("buildStamp"),
    drawerRoot: $("drawerRoot"), drawerBackdrop: $("drawerBackdrop"), drawerPanel: $("drawerPanel"),
    drawerKicker: $("drawerKicker"), drawerTitle: $("drawerTitle"), drawerMeta: $("drawerMeta"),
    drawerBody: $("drawerBody"), drawerClose: $("drawerClose")
  };

  // The page keeps running in a tab for hours while the game feeds it pushes, so
  // a stylesheet or script published after the tab opened is invisible until a
  // manual reload -- exactly how the tile layout went unseen for a whole round.
  // The stamp below is compared against the file the server returns; a different
  // stamp reloads the page once.
  const BUILD = "r15-20261129T0042";

  // The record browser is kept but switched off: this page shows the state of the
  // game that is running now.  The save is still read in the background -- the
  // presenter decodes the newest save for the roster, the advice column and the
  // nearby items -- it just never becomes something the reader picks.
  const SHOW_RECORDS = false;

  const CATEGORY_LABELS = {
    character: "角色记录", inventory: "物品记录", quest: "任务记录", quests: "任务记录",
    summary: "冒险概览", player: "冒险概览"
  };
  const KIND_LABELS = {
    character: "角色", inventory: "物品与装备", quests: "任务日志", summary: "冒险概览", empty: "冒险记录"
  };
  const CONNECTION_LABELS = {
    connected: "游戏在线", offline: "游戏暂时离线", unavailable: "游戏状态暂不可用",
    error: "游戏状态暂不可用", waiting: "等待游戏状态"
  };

  let socket = null;
  let socketGeneration = 0;
  let reconnectTimer = 0;
  let reconnectDelay = 500;
  let nonce = 0;
  let transportState = "connecting";
  let requestError = "";
  let currentPacket = null;
  let sessionChoices = [];
  let sourceChoices = [];
  let selectedSession = null;
  let selectedSource = null;
  let loading = true;
  let sessionSignature = "";
  let toastlessBusy = false;
  const listSearch = { inventory: "", quests: "" };
  const listPages = { inventory: 0, quests: 0 };
  const nearbyFilters = { gatherOnly: false, wholeLevel: false, selected: null,
    deadOpen: { enemy: false, neutral: false } };
  const LIST_PAGE_SIZE = 20;
  const ADVICE_SOURCE_LABELS = { rules: "规则", model: "模型" };
  // What the right-hand drawer is showing, if anything: {kind, key}.
  let drawerState = null;
  let drawerReturnFocus = null;
  let contentSignature = "";
  let drawerSignature = "";
  let adviceSignature = "";

  function element(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function cleanText(value) {
    return typeof value === "string" ? value.trim() : "";
  }

  function displayValue(value) {
    if (value === null || value === undefined || value === "") return "";
    if (typeof value === "number" && !Number.isFinite(value)) return "";
    if (typeof value === "string" || typeof value === "number") return String(value);
    return "";
  }

  function numericValue(value) {
    if (typeof value === "number") return Number.isFinite(value) ? value : null;
    if (typeof value === "string" && value.trim()) {
      const number = Number(value.trim());
      return Number.isFinite(number) ? number : null;
    }
    return null;
  }

  function formatCount(value) {
    const number = numericValue(value);
    return number === null ? displayValue(value) : String(Math.round(number));
  }

  function formatPercent(value) {
    const number = numericValue(value);
    return number === null ? displayValue(value) : number.toFixed(1);
  }

  function formatDate(value) {
    if (typeof value !== "string" || !value.trim()) return "";
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return "";
    return date.toLocaleString("zh-CN", { dateStyle: "medium", timeStyle: "short", hour12: false });
  }

  function arrayAt(object, key) {
    return object && Array.isArray(object[key]) ? object[key] : [];
  }

  // A fight repaints the page red and folds the bystanders away, but only when
  // the payload says so; "unknown" keeps the calm colours, because guessing
  // would flash the theme on and off every time a stranger walked past.
  function inCombat(view) {
    const combat = view && view.combat && typeof view.combat === "object" ? view.combat : null;
    return Boolean(combat && combat.known === true && combat.in_combat === true);
  }

  function combatEvidence(view) {
    const combat = view && view.combat && typeof view.combat === "object" ? view.combat : null;
    return combat && combat.known === true ? cleanText(combat.evidence) : "";
  }

  // The recipe lines the publisher already writes read "油泵 + 桶 → 油桶"; the
  // tile badge names the product, the drawer shows the whole line.
  function recipeProduct(line) {
    const text = cleanText(line);
    const cut = text.lastIndexOf("→");
    return cut >= 0 ? text.slice(cut + 1).trim() : "";
  }

  function craftProduct(item) {
    const named = cleanText(item && item.craft_product);
    if (named) return named;
    const products = arrayAt(item && item.recipes, "as_result").concat(arrayAt(item && item.recipes, "as_material"))
      .map(recipeProduct).filter(Boolean);
    return products.length ? products[0] : "";
  }

  function craftLabel(item) {
    const product = craftProduct(item);
    return product ? `可合成${product}` : "可合成";
  }

  function pendingName(node) {
    return Boolean(node && node.name_pending === true);
  }

  // No localised name: the game's own text stays, with a quiet "?" after it.
  // The marker is a small tone-down, not a sentence: a status the table does not
  // know is still a fact the reader can show.
  function nameMarker(node) {
    if (!pendingName(node)) return null;
    const marker = element("span", "name-unknown", "?");
    marker.title = "本地化里没有这个名字，显示的是游戏原文";
    return marker;
  }

  function nameSpan(node, className, missing) {
    const span = element("span", pendingName(node) ? `${className} name-pending` : className,
      namedText(node && node.name, missing));
    const marker = nameMarker(node);
    if (marker) span.append(marker);
    return span;
  }

  function nameHeading(tag, className, node, missing) {
    const heading = element(tag, className, namedText(node && node.name, missing));
    const marker = nameMarker(node);
    if (marker) heading.append(marker);
    return heading;
  }

  function signatureOf(value) {
    try { return JSON.stringify(value); } catch { return ""; }
  }

  // What the content area actually paints.  The provenance timestamp and the
  // advice block move with every push (the frame clock ticks), so leaving them in
  // the signature would rebuild the whole grid once a second for nothing.
  function contentSignatureFor(view) {
    if (!view) return "";
    return signatureOf([view.kind, view.title, view.notice, view.empty_message,
      view.combat, view.nearby_note, view.combat_note, view.characters, view.nearby,
      view.nearby_items, view.items, view.quests, view.summary]);
  }

  function makeCard(title, message, className = "empty-card") {
    const card = element("section", className);
    card.append(element("h2", "", title), element("p", "", message));
    return card;
  }

  function addPanel(container, title, countText) {
    const panel = element("section", "panel-card");
    const heading = element("div", "panel-heading");
    heading.append(element("h2", "", title));
    if (countText) heading.append(element("span", "panel-count", countText));
    const content = element("div", "panel-content");
    panel.append(heading, content);
    container.append(panel);
    return content;
  }

  function makeSourceLabel(source, index) {
    const label = cleanText(source && source.label);
    if (label) return label;
    const date = formatDate(source && source.recorded_at);
    return date ? `已保存记录 · ${date}` : `已保存记录 ${index + 1}`;
  }

  function makeSessionLabel(session, index) {
    const label = cleanText(session && session.label);
    if (label) return label;
    const date = formatDate(session && session.started_at);
    return date ? `冒险记录 · ${date}` : `历史记录 ${index + 1}`;
  }

  function currentSession() {
    return sessionChoices.find((session) => session && session.current) || null;
  }

  function updateSessionSelect() {
    const signature = JSON.stringify([
      selectedSession,
      ...sessionChoices.map((session) => [session && session.id, session && session.label, session && session.current, session && session.started_at])
    ]);
    if (signature === sessionSignature) return;
    sessionSignature = signature;

    const sessions = [];
    const current = currentSession();
    const currentLabel = cleanText(current && current.label);
    const currentOption = element("option", "", currentLabel || "最近一次游戏记录");
    currentOption.value = "";
    sessions.push(currentOption);

    let historyIndex = 0;
    for (const session of sessionChoices) {
      if (!session || typeof session.id !== "string" || !session.id || session.current) continue;
      historyIndex += 1;
      const option = element("option", "", makeSessionLabel(session, historyIndex - 1));
      option.value = session.id;
      sessions.push(option);
    }
    if (selectedSession && !sessionChoices.some((session) => session && session.id === selectedSession)) {
      const missing = element("option", "", "所选历史记录");
      missing.value = selectedSession;
      sessions.push(missing);
    }
    els.sessionSelect.replaceChildren(...sessions);
    els.sessionSelect.value = selectedSession || "";
  }

  function sourceCategory(source) {
    const category = cleanText(source && source.category).toLocaleLowerCase();
    return CATEGORY_LABELS[category] || "";
  }

  function sourceDescription(source) {
    const pieces = [];
    const category = sourceCategory(source);
    const date = formatDate(source && source.recorded_at);
    if (category) pieces.push(category);
    if (date) pieces.push(date);
    return pieces.join(" · ") || "已保存的游戏记录";
  }

  function renderSourceList() {
    const focused = document.activeElement;
    const focusedView = focused && focused.dataset ? focused.dataset.view : "";
    const focusedSource = focused && focused.dataset ? focused.dataset.sourceId : "";
    const buttons = [];
    const liveButton = element("button", `source-item${selectedSource === null ? " active" : ""}`);
    liveButton.type = "button";
    liveButton.dataset.view = "live";
    if (selectedSource === null) liveButton.setAttribute("aria-current", "page");
    const liveIcon = element("span", "source-icon live-icon", "●");
    liveIcon.setAttribute("aria-hidden", "true");
    const liveCopy = element("span", "source-copy");
    liveCopy.append(element("strong", "", "实时状态"), element("small", "", selectedSession ? "所选历史记录" : "当前游戏"));
    liveButton.append(liveIcon, liveCopy);
    liveButton.addEventListener("click", () => chooseSource(null));
    buttons.push(liveButton);

    let sourceIndex = 0;
    for (const source of SHOW_RECORDS ? sourceChoices : []) {
      if (!source || typeof source.id !== "string" || !source.id) continue;
      const index = sourceIndex++;
      const button = element("button", `source-item${selectedSource === source.id ? " active" : ""}`);
      button.type = "button";
      button.dataset.sourceId = source.id;
      if (selectedSource === source.id) button.setAttribute("aria-current", "page");
      const icon = element("span", "source-icon snapshot-icon", "◇");
      icon.setAttribute("aria-hidden", "true");
      const copy = element("span", "source-copy");
      copy.append(element("strong", "", makeSourceLabel(source, index)), element("small", "", "已保存的状态"));
      button.append(icon, copy);
      if (source.available === false) button.append(element("span", "source-state", "暂不可用"));
      button.addEventListener("click", () => chooseSource(source.id));
      buttons.push(button);
    }
    els.sourceNav.replaceChildren(...buttons);
    els.sourceCount.textContent = String(sourceIndex);
    if (els.sourceSection) els.sourceSection.hidden = !SHOW_RECORDS;
    els.sidebarEmpty.hidden = true;

    let restore = null;
    if (focusedView === "live") restore = els.sourceNav.querySelector('[data-view="live"]');
    else if (focusedSource) {
      restore = Array.from(els.sourceNav.querySelectorAll("[data-source-id]"))
        .find((node) => node.dataset.sourceId === focusedSource) || null;
    }
    if (restore) restore.focus({ preventScroll: true });
  }

  function selectedSessionLabel() {
    const session = sessionChoices.find((item) => item && item.id === selectedSession);
    if (!session) return "所选历史记录";
    const index = sessionChoices.filter((item) => item && !item.current).indexOf(session);
    return makeSessionLabel(session, Math.max(0, index));
  }

  function selectedSourceRecord() {
    return sourceChoices.find((source) => source && source.id === selectedSource) || null;
  }

  function currentView() {
    return currentPacket && currentPacket.view && typeof currentPacket.view === "object" ? currentPacket.view : null;
  }

  function isHistorical(view) {
    return Boolean(selectedSession || selectedSource || (view && view.provenance && view.provenance.mode === "record"));
  }

  function renderMode() {
    const view = currentView();
    const historical = isHistorical(view);
    els.modeCard.classList.toggle("mode-record", historical);
    els.modeCard.classList.toggle("mode-live", !historical);
    els.modeLabel.textContent = historical ? "历史记录" : "实时状态";

    let detail = "当前游戏";
    if (selectedSource) {
      const source = selectedSourceRecord();
      detail = source ? makeSourceLabel(source, Math.max(0, sourceChoices.indexOf(source))) : "所选历史记录";
    } else if (selectedSession) {
      detail = selectedSessionLabel();
    } else if (view && view.provenance && cleanText(view.provenance.label)) {
      detail = cleanText(view.provenance.label);
    }
    els.modeDetail.textContent = detail;

    const connection = currentPacket && currentPacket.connection;
    if (!historical && connection && connection.state !== "connected") els.modeDetail.textContent = "等待游戏连接";
    let gameLabel = "等待状态";
    if (historical) {
      gameLabel = "历史记录";
    } else if (connection) {
      gameLabel = cleanText(connection.label) || CONNECTION_LABELS[connection.state] || "游戏状态未知";
    } else if (transportState !== "connected") {
      gameLabel = "等待状态";
    }
    els.gameStatus.textContent = gameLabel;
    els.gameStatus.classList.toggle("status-online", !historical && connection && connection.state === "connected");
    els.gameStatus.classList.toggle("status-offline", !historical && connection && connection.state && connection.state !== "connected");

    const provenance = view && view.provenance;
    const recorded = formatDate(provenance && provenance.recorded_at)
      || formatDate(selectedSourceRecord() && selectedSourceRecord().recorded_at);
    els.recordedAt.hidden = !historical || !recorded;
    els.recordedAt.textContent = recorded ? `记录于 ${recorded}` : "";
    if (recorded) els.recordedAt.dateTime = provenance && provenance.recorded_at ? provenance.recorded_at : selectedSourceRecord().recorded_at;
  }

  function kindLabel(view) {
    const kind = cleanText(view && view.kind).toLocaleLowerCase();
    return KIND_LABELS[kind] || "冒险记录";
  }

  function renderHeading() {
    const view = currentView();
    const historical = isHistorical(view);
    const viewTitle = cleanText(view && view.title);
    const source = selectedSourceRecord();
    els.viewEyebrow.textContent = historical ? "DOS2 · 历史记录" : "DOS2 · 实时冒险";
    els.viewTitle.textContent = viewTitle || (source ? makeSourceLabel(source, Math.max(0, sourceChoices.indexOf(source))) : historical ? selectedSessionLabel() : "冒险概览");
    els.viewDescription.textContent = historical
      ? "所选冒险记录中的人物、物品与任务信息。"
      : "读取结果变化时，新的信息会自动出现在这里。";
  }

  // A pool is a number with a proportion behind it.  Each of the three used to be
  // its own bordered card with a bar under it -- three rows of about 30px per
  // character, and the bar only ever repeated the percentage printed beside it.
  // Now the three pools share one wrapping row of chips, the chip background fills
  // from the left by its own share, and the card takes a faint wash of the health
  // ratio, so a glance reads the card the way the bars did.
  function vitalPercent(metric) {
    const percent = Number(formatPercent(metric && metric.percent));
    if (!Number.isFinite(percent)) return null;
    return Math.min(100, Math.max(0, percent));
  }

  function appendVital(row, label, metric, className) {
    if (!metric || typeof metric !== "object") return false;
    const current = formatCount(metric.current);
    const maximum = formatCount(metric.max);
    const percent = vitalPercent(metric);
    if (!current && !maximum && percent === null) return false;

    const chip = element("span", `vital ${className}`);
    chip.append(element("span", "vital-label", label));
    const value = element("span", "vital-value");
    if (current && maximum) {
      value.append(element("span", "vital-current", current));
      value.append(element("span", "vital-max", `/${maximum}`));
    } else if (current) value.textContent = current;
    else if (maximum) value.textContent = `上限 ${maximum}`;
    else value.textContent = `${percent}%`;
    chip.append(value);
    chip.style.setProperty("--fill", `${percent === null ? 0 : percent}%`);
    chip.title = [label, `${current || "?"}${maximum ? ` / ${maximum}` : ""}`,
      percent === null ? "" : `${Math.round(percent)}%`].filter(Boolean).join(" ");
    row.append(chip);
    return true;
  }

  function namedText(value, fallback) {
    const name = cleanText(value);
    return name || fallback;
  }

  // A roster card carries only what a player reads mid-fight: the three pools,
  // what is cooling down and what is on the character.  Skills that are merely
  // learned, talents and attributes live in the drawer: they made every card six
  // times taller than the numbers it exists to show.
  function renderCharacter(container, character) {
    const card = element("article", "character-card");
    card.append(nameHeading("h3", "character-name", character, "未识别的角色"));
    if (pendingName(character)) card.classList.add("card-pending");
    const meta = cleanText(character && character.meta);
    if (meta) card.append(element("p", "character-meta", meta));
    const vitals = element("div", "vitals-row");
    let vitalCount = 0;
    vitalCount += appendVital(vitals, "生命", character && character.vitality, "vital-life") ? 1 : 0;
    vitalCount += appendVital(vitals, "物甲", character && character.physical_armor, "vital-physical") ? 1 : 0;
    vitalCount += appendVital(vitals, "魔甲", character && character.magic_armor, "vital-magic") ? 1 : 0;
    if (vitalCount) {
      const life = vitalPercent(character && character.vitality);
      if (life !== null) card.style.setProperty("--life", `${life}%`);
      card.append(vitals);
    }

    const skills = arrayAt(character, "skills").filter((skill) => skill && typeof skill === "object");
    const cooling = skills.filter((skill) => numericValue(skill.cooldown) > 0);
    const statuses = arrayAt(character, "statuses").filter((status) => status && typeof status === "object");
    // A card lists each status once.  Statuses the table cannot name stay on the
    // card as the game's own text with a quiet "?": they are still facts.
    const cardStatuses = [];
    const seenStatuses = new Set();
    for (const status of statuses) {
      const name = cleanText(status.name);
      if (!name || seenStatuses.has(name)) continue;
      seenStatuses.add(name);
      cardStatuses.push(status);
    }
    const cardChips = [];
    for (const skill of cooling) cardChips.push(chipNode(skill, "chip chip-cooldown", skillDetail));
    for (const status of cardStatuses) cardChips.push(chipNode(status, "chip chip-status", statusDetail));
    if (cardChips.length) {
      const chips = element("div", "character-chips");
      const row = element("div", "chip-row");
      const room = 6;
      for (const chip of cardChips.slice(0, room)) row.append(chip);
      chips.append(row);
      if (cardChips.length > room) {
        const more = element("button", "chip chip-more", `还有 ${cardChips.length - room} 项`);
        more.type = "button";
        more.addEventListener("click", () => openDrawer("character", cleanText(character && character.key)));
        chips.append(more);
      }
      card.append(chips);
    }

    const gearLine = worstGearLine(character);
    if (gearLine) {
      const gear = element("p", "character-gear", gearLine);
      gear.title = gearLine;
      card.append(gear);
    } else if (cleanText(character && character.gear_note)) {
      // The slots and base armour were read, but the level was not, so there is
      // no honest "most worth replacing" pick to name.
      card.append(element("p", "character-gear character-gear-note",
        cleanText(character.gear_note)));
    }

    const key = cleanText(character && character.key);
    if (key) {
      const button = element("button", "character-drawer-button", "详情");
      button.type = "button";
      button.dataset.characterKey = key;
      button.setAttribute("aria-haspopup", "dialog");
      const counts = [];
      if (skills.length) counts.push(`技能 ${skills.length}`);
      if (arrayAt(character, "talents").length) counts.push(`天赋 ${arrayAt(character, "talents").length}`);
      if (arrayAt(character, "attributes").length) counts.push(`属性 ${arrayAt(character, "attributes").length}`);
      if (counts.length) button.append(element("span", "character-drawer-counts", counts.join(" · ")));
      button.addEventListener("click", () => openDrawer("character", key));
      card.append(button);
    }
    container.append(card);
  }

  function renderCharacterPanel(container, title, characters) {
    const content = addPanel(container, title, `${characters.length} 位`);
    content.classList.add("character-panel");
    const grid = element("div", "character-grid");
    for (const character of characters) {
      if (character && typeof character === "object") renderCharacter(grid, character);
    }
    content.append(grid);
  }

  function nearbyFaction(character) {
    const faction = cleanText(character && character.faction).toLocaleLowerCase();
    if (faction === "enemy" || faction === "neutral") return faction;
    return cleanText(character && character.meta).startsWith("敌人") ? "enemy" : "neutral";
  }

  function characterDistance(character) {
    const distance = numericValue(character && character.distance);
    if (distance !== null) return distance;
    const match = cleanText(character && character.meta).match(/·\s*([0-9]+(?:\.[0-9]+)?)\s*米/);
    return match ? Number(match[1]) : Number.POSITIVE_INFINITY;
  }

  // A fight leaves a field of bodies; they would fill the panel one card each.
  // Fallen characters fold into one line by default, and the open state lives in
  // this page session only (a reload starts folded again).
  function renderFoldedDead(container, faction, title, dead) {
    const open = nearbyFilters.deadOpen[faction] === true;
    const panel = element("section", "panel-card nearby-folded-panel");
    const button = element("button", `nearby-folded-toggle${open ? " open" : ""}`,
      `${title} · 已倒下 ${dead.length} 位${open ? "（点一下收起）" : "（点一下展开）"}`);
    button.type = "button";
    button.id = `nearbyDeadToggle-${faction}`;
    button.setAttribute("aria-expanded", String(open));
    button.addEventListener("click", () => {
      nearbyFilters.deadOpen[faction] = !open;
      render();
    });
    panel.append(button);
    if (open) {
      const grid = element("div", "character-grid");
      for (const character of dead) {
        if (character && typeof character === "object") renderCharacter(grid, character);
      }
      panel.append(grid);
    }
    container.append(panel);
    return true;
  }

  // The bystanders are the least urgent thing on the page: they are read only to
  // know who is standing where.  Out of combat their numbers are noise, so the
  // panel lists a name and a distance per row and the pools only appear once a
  // fight makes them matter.  Clicking a row still opens the full card in the
  // drawer.
  function renderNearbyCompactList(container, title, characters) {
    const content = addPanel(container, title, `${characters.length} 位`);
    const list = element("div", "nearby-compact-list");
    for (const character of characters) {
      const name = namedText(character && character.name, "未识别的角色");
      const distance = formatMeters(characterDistance(character));
      const row = element("button", "nearby-compact-row");
      row.type = "button";
      const label = element("span", pendingName(character) ? "nearby-compact-name name-pending" : "nearby-compact-name", name);
      const marker = nameMarker(character);
      if (marker) label.append(marker);
      row.append(label);
      if (distance) row.append(element("span", "nearby-compact-distance", distance));
      const key = cleanText(character && character.key);
      const meta = cleanText(character && character.meta);
      const hint = [name, meta, distance].filter(Boolean).join(" · ");
      if (hint) row.title = hint;
      if (key) {
        row.dataset.characterKey = key;
        row.setAttribute("aria-haspopup", "dialog");
        row.addEventListener("click", () => openDrawer("character", key));
      }
      list.append(row);
    }
    content.append(list);
    return true;
  }

  function nearbyGroups(nearby) {
    const groups = { enemy: [], neutral: [] };
    for (const character of nearby) {
      if (character && typeof character === "object") groups[nearbyFaction(character)].push(character);
    }
    groups.enemy.sort((first, second) => characterDistance(first) - characterDistance(second));
    groups.neutral.sort((first, second) => characterDistance(first) - characterDistance(second));
    return groups;
  }

  // One faction, one panel: enemies keep their full cards through a fight, and the
  // bystanders either drop to the compact list (out of combat) or are left out
  // entirely (in combat, where nothing but the fight is worth the room).
  function renderNearbyFaction(container, faction, list, fighting) {
    if (!list.length) return 0;
    if (faction === "neutral" && fighting) return 0;
    const title = faction === "enemy" ? "附近 · 敌对" : "附近 · 中立";
    const alive = list.filter((character) => character.dead !== true);
    const dead = list.filter((character) => character.dead === true);
    let rendered = 0;
    if (alive.length) {
      if (faction === "neutral" && !fighting) renderNearbyCompactList(container, title, alive);
      else renderCharacterPanel(container, title, alive);
      rendered += 1;
    }
    if (dead.length) { renderFoldedDead(container, faction, title, dead); rendered += 1; }
    return rendered;
  }

  function formatMeters(value) {
    const distance = numericValue(value);
    if (distance === null) return "";
    return `${Math.round(distance * 10) / 10} 米`;
  }

  function nearbyItemsBadges(section, status, counts) {
    const badges = element("div", "nearby-badges");
    const age = cleanText(section.age_label);
    if (status === "ok") {
      const within = numericValue(counts.within);
      if (within !== null) badges.append(element("span", "panel-count", `${within} 件`));
      const high = numericValue(counts.high_value);
      if (high !== null && high > 0) badges.append(element("span", "nearby-high-badge", `高价值 ${high}`));
      const gatherable = numericValue(counts.gatherable);
      if (gatherable !== null && gatherable > 0) badges.append(element("span", "nearby-gather-badge", `采集物 ${gatherable}`));
      const corpseItems = numericValue(counts.corpse_items);
      if (corpseItems !== null && corpseItems > 0) badges.append(element("span", "nearby-corpses-badge", `尸体上 ${corpseItems}`));
    }
    if (age) badges.append(element("span", "nearby-age", age));
    return badges.childElementCount ? badges : null;
  }

  function recipeLines(item) {
    const recipes = item.recipes && typeof item.recipes === "object" ? item.recipes : null;
    if (!recipes) return [];
    const lines = [];
    const uses = Array.isArray(recipes.as_material) ? recipes.as_material.filter(Boolean) : [];
    const made = Array.isArray(recipes.as_result) ? recipes.as_result.filter(Boolean) : [];
    if (uses.length) {
      const total = numericValue(recipes.material_total);
      const more = total !== null && total > uses.length ? `（还有 ${total - uses.length} 条）` : "";
      lines.push(`作为材料：${uses.join("；")}${more}`);
    }
    if (made.length) {
      const total = numericValue(recipes.result_total);
      const more = total !== null && total > made.length ? `（还有 ${total - made.length} 条）` : "";
      lines.push(`怎么合成：${made.join("；")}${more}`);
    }
    return lines;
  }

  function tileDetailText(item) {
    const parts = [];
    const value = numericValue(item.value);
    if (value !== null) parts.push(`价值 ${formatCount(value)} 金`);
    const distance = formatMeters(item.distance);
    if (distance) parts.push(distance);
    const location = cleanText(item.location);
    if (location) parts.push(location);
    for (const line of recipeLines(item)) parts.push(line);
    return parts.join(" · ");
  }

  function tileValueChip(item) {
    const value = numericValue(item.value);
    if (value === null) return element("span", "nearby-tile-value value-unknown", "价值未知");
    const chip = element("span", value > 0 ? "nearby-tile-value value-known" : "nearby-tile-value",
      `${formatCount(value)} 金`);
    chip.title = `价值 ${formatCount(value)} 金`;
    return chip;
  }

  function renderNearbyTile(grid, item) {
    const high = cleanText(item.tier) === "high";
    const gatherable = item.gatherable === true;
    const craftable = item.craftable === true;
    const selected = nearbyFilters.selected && item.key === nearbyFilters.selected;
    const tile = element("button", `nearby-tile${gatherable ? " nearby-tile-gather" : ""}`
      + `${high ? " nearby-tile-high" : ""}${craftable ? " nearby-tile-craft" : ""}`
      + `${selected ? " nearby-tile-selected" : ""}`);
    tile.type = "button";
    tile.title = [item.name, tileDetailText(item)].filter(Boolean).join(" — ");
    tile.setAttribute("aria-pressed", String(Boolean(selected)));
    tile.append(element("span", "nearby-tile-name", namedText(item.name, "未识别的物品")));
    const middle = element("span", "nearby-tile-row nearby-tile-facts");
    middle.append(tileValueChip(item));
    middle.append(element("span", "nearby-tile-distance", formatMeters(item.distance) || "距离未知"));
    tile.append(middle);
    const row = element("span", "nearby-tile-row");
    const badges = element("span", "nearby-tile-badges");
    const ladder = [];
    if (craftable) ladder.push(["nearby-tile-badge-craft", craftLabel(item), craftProduct(item)]);
    if (high) ladder.push(["nearby-tile-badge-high", cleanText(item.tier_label), cleanText(item.tier_label)]);
    if (gatherable) ladder.push(["nearby-tile-badge-gather", cleanText(item.gather_label), cleanText(item.gather_label)]);
    if (item.container === true) ladder.push(["", "容器", "容器"]);
    for (const [kind, label, hint] of ladder) {
      if (!label) continue;
      const badge = element("span", `nearby-tile-badge${kind ? " " + kind : ""}`, label);
      if (hint && hint !== label) badge.title = hint;
      badges.append(badge);
    }
    if (badges.childElementCount) row.append(badges);
    const amount = numericValue(item.amount);
    if (amount !== null && amount > 1) row.append(element("span", "nearby-tile-amount", `× ${formatCount(amount)}`));
    tile.append(row);
    tile.addEventListener("click", () => {
      // The tile opens the item drawer: the whole formula belongs there, not in
      // a strip that pushes the rest of the grid off the screen.
      nearbyFilters.selected = item.key;
      openDrawer("item", item.key);
      render();
    });
    grid.append(tile);
    return true;
  }

  // Tiles are grouped by the container or body they belong to, so a chest's four
  // wares read as one block instead of four rows repeating "在箱子里".
  function groupNearbyItems(items) {
    const groups = [];
    const byKey = new Map();
    for (const item of items) {
      const key = cleanText(item.unit_guid) || cleanText(item.key) || "loose";
      let group = byKey.get(key);
      if (!group) {
        group = { key, items: [], location: cleanText(item.location), count: 0,
                  name: cleanText(item.unit_name), origin: cleanText(item.origin) };
        byKey.set(key, group);
        groups.push(group);
      }
      group.items.push(item);
      group.location = group.location || cleanText(item.location);
    }
    return groups;
  }

  function renderNearbyTileGroups(content, items) {
    const shown = [];
    let loose = null;
    for (const group of groupNearbyItems(items)) {
      const labelled = group.origin !== "ground" || group.items.length > 1;
      if (!labelled && loose) {
        // A run of single loose items shares one grid, so the tiles pack into
        // columns instead of one full-width strip each.
        for (const item of group.items) if (renderNearbyTile(loose, item)) shown.push(item);
        continue;
      }
      if (labelled) {
        const header = element("div", "nearby-group");
        const title = group.location || (group.origin === "corpse" ? "尸体上" : "同一处");
        header.append(element("span", "nearby-group-title",
          group.name && group.name !== "尸体" ? `${title} · ${group.name}` : title));
        header.append(element("span", "nearby-group-count", `${group.items.length} 件`));
        content.append(header);
      }
      const grid = element("div", "nearby-tile-grid");
      for (const item of group.items) if (renderNearbyTile(grid, item)) shown.push(item);
      if (!grid.childElementCount) continue;
      content.append(grid);
      loose = labelled ? null : grid;
    }
    return shown;
  }

  // The item detail lives in the right-hand drawer now; the panel keeps the
  // grid plus one line saying which tile is open, so a long formula never pushes
  // the rest of the grid off the screen.
  function renderNearbySelectionNote(content, items) {
    if (!nearbyFilters.selected) return null;
    const item = items.find((entry) => cleanText(entry.key) === nearbyFilters.selected);
    if (!item) return null;
    const box = element("div", "nearby-selected-note");
    box.append(element("span", "nearby-selected-name", namedText(item.name, "未识别的物品")));
    const lines = recipeLines(item);
    box.append(element("span", "nearby-selected-text",
      lines.length ? lines.join(" · ") : "这件物品不参与任何合成公式。"));
    const open = element("button", "nearby-selected-open", "在右侧展开");
    open.type = "button";
    open.addEventListener("click", () => openDrawer("item", item.key));
    box.append(open);
    content.append(box);
    return item;
  }

  function appendNearbyGatherFilter(content, count, levelCount, withinCount, radius) {
    const bar = element("div", "nearby-filter-bar");
    const addButton = (id, label, active, key) => {
      const button = element("button", `nearby-filter-toggle${active ? " active" : ""}`, label);
      button.type = "button";
      button.id = id;
      button.setAttribute("aria-pressed", String(active));
      button.addEventListener("click", () => {
        nearbyFilters[key] = !nearbyFilters[key];
        render();
      });
      bar.append(button);
    };
    addButton("nearbyGatherToggle", nearbyFilters.gatherOnly ? `只看采集物（${count}）` : "只看采集物",
      nearbyFilters.gatherOnly, "gatherOnly");
    // The user asked to see everything the reader knows and filter afterwards,
    // so the far rows are one click away instead of hidden behind an empty box.
    if (levelCount > withinCount) {
      addButton("nearbyWholeLevelToggle",
        nearbyFilters.wholeLevel ? `只看 ${formatCount(radius)} 米内（${withinCount}）` : `显示整层（${levelCount}）`,
        nearbyFilters.wholeLevel, "wholeLevel");
    }
    content.append(bar);
  }

  function renderNearbyItems(container, section) {
    if (!section || typeof section !== "object") return 0;
    const status = cleanText(section.status) || "unavailable";
    const title = cleanText(section.title) || "附近可拾取物品";
    const counts = section.counts && typeof section.counts === "object" ? section.counts : {};
    const panel = element("section", "panel-card nearby-items-panel");
    const heading = element("div", "panel-heading");
    heading.append(element("h2", "", title));
    const badges = status === "unavailable" ? null : nearbyItemsBadges(section, status, counts);
    if (badges) heading.append(badges);
    panel.append(heading);

    const content = element("div", "panel-content");
    panel.append(content);
    container.append(panel);

    const shown = [];
    let allItems = [];
    if (status === "ok" || status === "empty") {
      const withinItems = arrayAt(section, "items").filter((item) => item && typeof item === "object");
      const levelItems = arrayAt(section, "all_items").filter((item) => item && typeof item === "object");
      allItems = nearbyFilters.wholeLevel && levelItems.length ? levelItems
        : (status === "ok" ? withinItems : []);
      const gatherItems = allItems.filter((item) => item.gatherable === true);
      appendNearbyGatherFilter(content, gatherItems.length, levelItems.length, withinItems.length,
        numericValue(section.radius));
      const tiles = nearbyFilters.gatherOnly ? gatherItems : allItems;
      for (const item of renderNearbyTileGroups(content, tiles)) shown.push(item);
      renderNearbySelectionNote(content, allItems);
    }
    if (!shown.length && status === "ok" && nearbyFilters.gatherOnly) {
      const empty = element("div", "section-empty nearby-items-empty");
      empty.append(element("span", "nearby-items-message", "附近没有采集物。"));
      empty.append(element("small", "nearby-items-hint", `关掉「只看采集物」可以看全部 ${allItems.length} 件。`));
      content.append(empty);
    } else if (!shown.length) {
      const empty = element("div", status === "unavailable"
        ? "section-empty nearby-items-unavailable"
        : "section-empty nearby-items-empty");
      empty.append(element("span", "nearby-items-message", cleanText(section.message) || (status === "unavailable"
        ? "还没读到：附近的物品清单尚未发布。"
        : "附近没有可拾取物品。")));
      const hint = cleanText(section.hint);
      if (hint) empty.append(element("small", "nearby-items-hint", hint));
      content.append(empty);
    }

    const note = cleanText(section.note);
    const source = cleanText(section.distance_source);
    const sourceNote = source === "osiris" ? "距离由游戏内查询得到。" : source === "save" ? "距离由存档坐标估算。" : "";
    if (note || sourceNote) {
      // The provenance is three sentences long and used to sit under every list;
      // folded into a one-line summary it stops pushing the tiles off screen.
      const footer = element("details", "nearby-items-note");
      // With nothing to show the provenance *is* the content, so it stays open;
      // under a full grid it folds away to one line.
      if (status !== "ok") footer.open = true;
      const summary = element("summary", "nearby-items-note-summary",
        sourceNote ? `${sourceNote} 来源与范围` : "来源与范围");
      footer.append(summary);
      if (note) footer.append(element("span", "nearby-items-note-text", note));
      content.append(footer);
    }
    return 1;
  }

  function appendListTools(content, key, title, total, matching) {
    const tools = element("div", "list-tools");
    const label = element("label", "list-search");
    label.append(element("span", "", `筛选${title}`));
    const search = element("input", "list-search-input");
    search.id = `search-${key}`;
    search.type = "search";
    search.autocomplete = "off";
    search.placeholder = "输入名称或内容";
    search.setAttribute("aria-label", `筛选${title}`);
    search.value = listSearch[key];
    search.addEventListener("input", () => {
      listSearch[key] = search.value;
      listPages[key] = 0;
      render();
    });
    label.append(search);
    tools.append(label, element("span", "list-count", `显示 ${matching} / ${total}`));
    content.append(tools);
  }

  function appendPagination(content, key, title, page, pageCount, total) {
    if (pageCount <= 1) return;
    const pagination = element("nav", "pagination");
    pagination.setAttribute("aria-label", `${title}分页`);
    const previous = element("button", "", "上一页");
    previous.type = "button";
    previous.id = `${key}Previous`;
    previous.disabled = page <= 0;
    previous.setAttribute("aria-label", `${title}上一页`);
    previous.addEventListener("click", () => { listPages[key] = Math.max(0, page - 1); render(); });
    const next = element("button", "", "下一页");
    next.type = "button";
    next.id = `${key}Next`;
    next.disabled = page >= pageCount - 1;
    next.setAttribute("aria-label", `${title}下一页`);
    next.addEventListener("click", () => { listPages[key] = Math.min(pageCount - 1, page + 1); render(); });
    pagination.append(previous, element("span", "", `第 ${page + 1} / ${pageCount} 页 · ${total} 条`), next);
    content.append(pagination);
  }

  function renderInventory(container, items) {
    const content = addPanel(container, "物品", `${items.length} 件`);
    if (!items.length) {
      content.append(element("div", "section-empty", "这份记录中没有物品。"));
      return;
    }
    const query = listSearch.inventory.trim().toLocaleLowerCase();
    const matching = query ? items.filter((item) => item && `${cleanText(item.name)} ${displayValue(item.quantity)}`.toLocaleLowerCase().includes(query)) : items;
    appendListTools(content, "inventory", "物品", items.length, matching.length);
    if (!matching.length) {
      content.append(element("div", "section-empty", "没有找到匹配的物品。"));
      return;
    }
    const pageCount = Math.ceil(matching.length / LIST_PAGE_SIZE);
    const page = Math.min(listPages.inventory, pageCount - 1);
    listPages.inventory = page;
    const list = element("div", "inventory-list");
    for (const item of matching.slice(page * LIST_PAGE_SIZE, (page + 1) * LIST_PAGE_SIZE)) {
      if (!item || typeof item !== "object") continue;
      const row = element("div", "inventory-row");
      const name = element("div", "inventory-name");
      name.append(element("span", "", namedText(item.name, "未识别的物品")));
      const details = [];
      if (cleanText(item.name_note)) details.push(cleanText(item.name_note));
      if (cleanText(item.container) && !["随身携带", "队伍物品记录"].includes(item.container)) details.push(`存放在${cleanText(item.container)}`);
      if (details.length) name.append(element("small", "inventory-caption", details.join(" · ")));
      row.append(name);
      const quantity = displayValue(item.quantity);
      if (quantity) row.append(element("span", "inventory-quantity", `× ${quantity}`));
      list.append(row);
    }
    if (list.childElementCount) content.append(list);
    else content.append(element("div", "section-empty", "这份记录中没有可显示的物品。"));
    appendPagination(content, "inventory", "物品", page, pageCount, matching.length);
  }

  function renderQuests(container, quests) {
    const content = addPanel(container, "任务日志", `${quests.length} 项`);
    if (!quests.length) {
      content.append(element("div", "section-empty", "这份记录中没有任务条目。"));
      return;
    }
    const query = listSearch.quests.trim().toLocaleLowerCase();
    const matching = query ? quests.filter((quest) => quest && [cleanText(quest.title), displayValue(quest.state), ...arrayAt(quest, "updates").map(cleanText)].join(" ").toLocaleLowerCase().includes(query)) : quests;
    appendListTools(content, "quests", "任务", quests.length, matching.length);
    if (!matching.length) {
      content.append(element("div", "section-empty", "没有找到匹配的任务。"));
      return;
    }
    const pageCount = Math.ceil(matching.length / LIST_PAGE_SIZE);
    const page = Math.min(listPages.quests, pageCount - 1);
    listPages.quests = page;
    const list = element("div", "quest-list");
    for (const quest of matching.slice(page * LIST_PAGE_SIZE, (page + 1) * LIST_PAGE_SIZE)) {
      if (!quest || typeof quest !== "object") continue;
      const card = element("article", "quest-card");
      const heading = element("div", "quest-heading");
      heading.append(element("h3", "", namedText(quest.title, "未识别的任务")));
      const state = displayValue(quest.state);
      if (state) heading.append(element("span", "quest-state", state));
      card.append(heading);
      const updates = arrayAt(quest, "updates").map(cleanText).filter(Boolean);
      if (updates.length) {
        const entries = element("ul", "quest-updates");
        for (const update of updates) entries.append(element("li", "", update));
        card.append(entries);
      }
      list.append(card);
    }
    if (list.childElementCount) content.append(list);
    else content.append(element("div", "section-empty", "这份记录中没有可显示的任务条目。"));
    appendPagination(content, "quests", "任务", page, pageCount, matching.length);
  }

  function renderSummary(container, entries) {
    const visible = entries.filter((entry) => entry && typeof entry === "object" && displayValue(entry.value));
    if (!visible.length) return;
    const content = addPanel(container, "冒险概览");
    const grid = element("div", "summary-grid");
    for (const entry of visible) {
      const item = element("div", "summary-item");
      item.append(element("span", "summary-label", namedText(entry.label, "记录")));
      item.append(element("span", "summary-value", displayValue(entry.value)));
      grid.append(item);
    }
    content.append(grid);
  }

  function drawerSection(title, countText) {
    const section = element("section", "drawer-section");
    const heading = element("h3", "", title);
    if (countText) heading.append(element("span", "drawer-count", countText));
    section.append(heading);
    return section;
  }

  function chipNode(record, className, describe) {
    const chip = element("span", className);
    chip.append(nameSpan(record, "chip-name", "未识别的名称"));
    const detail = describe(record);
    if (detail) chip.append(element("span", "chip-detail", detail));
    if (pendingName(record)) chip.classList.add("chip-pending");
    const hint = [namedText(record.name, ""), detail].filter(Boolean).join(" · ");
    if (hint) chip.title = hint;
    return chip;
  }

  function chipRow(records, className, describe) {
    const row = element("div", "chip-row");
    for (const record of records) {
      if (!record || typeof record !== "object") continue;
      row.append(chipNode(record, className, describe));
    }
    return row;
  }

  function skillDetail(skill) {
    const turns = numericValue(skill && skill.cooldown);
    if (turns !== null && turns > 0) return `还剩 ${formatCount(turns)} 回合`;
    return cleanText(skill && skill.state);
  }

  function statusDetail(status) {
    const turns = numericValue(status && status.turns);
    return turns !== null && turns > 0 ? `还剩 ${formatCount(turns)} 回合` : "";
  }

  function appendDrawerList(section, records, nameKey, stateKey, missingName, describe) {
    const list = element("ul", "drawer-list");
    for (const record of records) {
      if (!record || typeof record !== "object") continue;
      const item = element("li", "");
      item.append(nameSpan(record, "drawer-list-name", missingName));
      const detail = describe ? describe(record) : displayValue(record[stateKey]);
      if (detail) item.append(element("span", "drawer-list-detail", detail));
      list.append(item);
    }
    if (list.childElementCount) section.append(list);
    else section.append(element("div", "detail-empty", "没有可列出的内容"));
  }

  // `armor_basis: "base"` means the number is the stats row's base armour: the
  // engine's per-instance level correction is not in the installed resources
  // (round 14), so the page says 「基础」 instead of pretending to be exact.
  function armorText(row, field, label) {
    const number = numericValue(row && row[field]);
    if (number === null) return "";
    return `${label} ${formatCount(number)}${cleanText(row && row.armor_basis) === "base" ? "（基础）" : ""}`;
  }

  function worstGearLine(character) {
    const gear = character && character.worst_gear && typeof character.worst_gear === "object" ? character.worst_gear : null;
    if (!gear) return null;
    const name = namedText(gear.name, "未识别的装备");
    const pieces = [name];
    const level = numericValue(gear.level);
    if (level !== null) pieces.push(`${formatCount(level)} 级`);
    const armor = armorText(gear, "armor", "护甲");
    if (armor) pieces.push(armor);
    const magic = armorText(gear, "magic_armor", "魔甲");
    if (magic) pieces.push(magic);
    // The slot is only worth saying when the item's name does not already say it.
    const slot = cleanText(gear.slot_label);
    if (slot && !name.includes(slot)) pieces.push(slot);
    return `最该换：${pieces.join(" · ")}`;
  }

  function drawerCharacterBody(character) {
    const nodes = [];
    const gearLine = worstGearLine(character);
    if (gearLine) {
      const section = drawerSection("最该换的装备");
      section.append(element("p", "drawer-note", gearLine));
      nodes.push(section);
    } else if (cleanText(character && character.gear_note)) {
      const section = drawerSection("身上的装备");
      section.append(element("p", "drawer-note", cleanText(character.gear_note)));
      nodes.push(section);
    }
    const equipped = arrayAt(character, "equipped").filter((row) => row && typeof row === "object");
    if (equipped.length) {
      const section = drawerSection("身上的装备", `${equipped.length} 件`);
      appendDrawerList(section, equipped, "name", "", "未识别的装备", (row) => {
        const pieces = [];
        const slot = cleanText(row.slot_label);
        if (slot) pieces.push(slot);
        const level = numericValue(row.level);
        if (level !== null) pieces.push(`${formatCount(level)} 级`);
        else if (row.level_missing === true) pieces.push("等级读不到");
        const armor = armorText(row, "armor", "护甲");
        if (armor) pieces.push(armor);
        const magic = armorText(row, "magic_armor", "魔甲");
        if (magic) pieces.push(magic);
        const rarity = cleanText(row.rarity);
        if (rarity) pieces.push(rarity);
        return pieces.join(" · ");
      });
      nodes.push(section);
    }

    const skills = arrayAt(character, "skills").filter((skill) => skill && typeof skill === "object");
    const cooling = skills.filter((skill) => numericValue(skill.cooldown) > 0);
    const active = skills.filter((skill) => !(numericValue(skill.cooldown) > 0) && skill.state === "已启用");
    const owned = skills.filter((skill) => !(numericValue(skill.cooldown) > 0) && skill.state !== "已启用");
    const skillSection = drawerSection("技能", `${skills.length} 个`);
    if (character && character.skills_known === false) {
      skillSection.append(element("div", "detail-empty", "附近单位不采集技能"));
    } else if (!skills.length) {
      skillSection.append(element("div", "detail-empty", "暂无已读取的技能"));
    } else {
      if (cooling.length) {
        skillSection.append(element("h4", "drawer-subhead", `冷却中 ${cooling.length}`));
        skillSection.append(chipRow(cooling, "chip chip-cooldown", skillDetail));
      }
      if (active.length) {
        skillSection.append(element("h4", "drawer-subhead", `可施放 ${active.length}`));
        skillSection.append(chipRow(active, "chip", skillDetail));
      }
      if (owned.length) {
        skillSection.append(element("h4", "drawer-subhead", `已获得 ${owned.length}`));
        skillSection.append(chipRow(owned, "chip chip-owned", (skill) => cleanText(skill.state)));
      }
    }
    nodes.push(skillSection);

    const statuses = arrayAt(character, "statuses").filter((status) => status && typeof status === "object");
    const statusSection = drawerSection("状态效果", `${statuses.length}`);
    if (statuses.length) statusSection.append(chipRow(statuses, "chip", statusDetail));
    else statusSection.append(element("div", "detail-empty",
      character && character.statuses_known === false ? "状态效果尚未读取" : "暂无状态效果"));
    nodes.push(statusSection);

    // A merchant's or an enemy's gear is worth knowing before buying or stealing;
    // when the reader has none, the drawer says which reader is missing it.
    if (!equipped.length) {
      const gearSection = drawerSection("身上的装备");
      gearSection.append(element("div", "drawer-empty-gear",
        character && character.skills_known === false
          ? "这一位的装备读不到：存档里没有他的背包记录，观察器也只报生命与护甲。"
          : "这一位的装备读不到：队伍记录里没有他身上的物品。"));
      nodes.push(gearSection);
    }

    const talents = arrayAt(character, "talents").filter((talent) => talent && typeof talent === "object");
    if (talents.length) {
      const section = drawerSection("天赋", `${talents.length}`);
      appendDrawerList(section, talents, "name", "", "未识别的天赋", null);
      nodes.push(section);
    }

    const attributes = arrayAt(character, "attributes").filter((attribute) => attribute
      && cleanText(attribute.label) && displayValue(attribute.value));
    if (attributes.length) {
      const section = drawerSection("属性", `${attributes.length}`);
      const grid = element("div", "drawer-attributes");
      for (const attribute of attributes) {
        const row = element("div", "attribute-row");
        row.append(element("span", "attribute-name", attribute.label),
          element("span", "attribute-value", displayValue(attribute.value)));
        grid.append(row);
      }
      section.append(grid);
      nodes.push(section);
    }
    return nodes;
  }

  function recipeLineNode(line) {
    const text = cleanText(line);
    const cut = text.lastIndexOf("→");
    const row = element("div", "recipe-line");
    if (cut < 0) {
      row.append(element("span", "recipe-materials", text));
      return row;
    }
    row.append(element("span", "recipe-materials", text.slice(0, cut).trim()));
    row.append(element("span", "recipe-arrow", "→"));
    row.append(element("span", "recipe-product", text.slice(cut + 1).trim()));
    return row;
  }

  function drawerItemBody(item) {
    const nodes = [];
    const facts = drawerSection("物品信息");
    const grid = element("div", "drawer-attributes");
    const addFact = (label, value) => {
      const text = displayValue(value);
      if (!text) return;
      const row = element("div", "attribute-row");
      row.append(element("span", "attribute-name", label), element("span", "attribute-value", text));
      grid.append(row);
    };
    addFact("距离", formatMeters(item && item.distance));
    const value = numericValue(item && item.value);
    addFact("价值", value === null ? "未知" : `${formatCount(value)} 金`);
    const amount = numericValue(item && item.amount);
    addFact("堆叠数量", amount !== null && amount > 1 ? formatCount(amount) : "");
    addFact("等级", cleanText(item && item.tier_label));
    addFact("位置", cleanText(item && item.location));
    addFact("来源", cleanText(item && item.name_note));
    if (grid.childElementCount) facts.append(grid);
    else facts.append(element("div", "detail-empty", "没有可列出的信息"));
    nodes.push(facts);

    const recipes = item && item.recipes && typeof item.recipes === "object" ? item.recipes : null;
    const made = arrayAt(recipes, "as_result");
    const materials = arrayAt(recipes, "as_material");
    const section = drawerSection("合成配方", `${made.length + materials.length} 条`);
    if (!recipes || (!made.length && !materials.length)) {
      section.append(element("div", "detail-empty", "这件物品不参与任何合成公式。"));
    } else {
      if (made.length) {
        section.append(element("h4", "drawer-subhead", "怎么得到它"));
        for (const line of made) section.append(recipeLineNode(line));
      }
      if (materials.length) {
        section.append(element("h4", "drawer-subhead", "它能拿去做"));
        for (const line of materials) section.append(recipeLineNode(line));
      }
      const more = numericValue(recipes.material_total) > materials.length
        || numericValue(recipes.result_total) > made.length;
      if (more) section.append(element("p", "drawer-note", "公式比列出的多，这里只列出最接近的几条。"));
    }
    nodes.push(section);
    return nodes;
  }

  function drawerNode() {
    if (!drawerState) return null;
    const view = currentView();
    if (drawerState.kind === "character") {
      const characters = arrayAt(view, "characters").concat(arrayAt(view, "nearby"));
      return characters.find((character) => character && character.key === drawerState.key) || null;
    }
    const section = view && view.nearby_items && typeof view.nearby_items === "object" ? view.nearby_items : null;
    const items = arrayAt(section, "items").concat(arrayAt(section, "all_items"));
    return items.find((item) => item && item.key === drawerState.key) || null;
  }

  function renderDrawer() {
    if (!drawerState) return;
    const node = drawerNode();
    if (!node) {
      closeDrawer();
      return;
    }
    const signature = signatureOf([drawerState.kind, drawerState.key, node]);
    if (signature === drawerSignature) return;
    drawerSignature = signature;
    els.drawerKicker.textContent = drawerState.kind === "character" ? "角色详情" : "物品详情";
    els.drawerTitle.replaceChildren(namedText(node.name, "未识别的名称"));
    const titleMarker = drawerState.kind === "character" ? nameMarker(node) : null;
    if (titleMarker) els.drawerTitle.append(titleMarker);
    if (drawerState.kind === "character") {
      const pieces = [cleanText(node.meta)];
      const gearLine = worstGearLine(node);
      if (gearLine) pieces.push(gearLine);
      els.drawerMeta.textContent = pieces.filter(Boolean).join(" · ");
    } else {
      const pieces = [formatMeters(node.distance)];
      const value = numericValue(node.value);
      if (value !== null) pieces.push(`价值 ${formatCount(value)} 金`);
      const product = node.craftable === true ? craftProduct(node) : "";
      if (product) pieces.push(`可合成${product}`);
      els.drawerMeta.textContent = pieces.filter(Boolean).join(" · ");
    }
    const builder = drawerState.kind === "character" ? drawerCharacterBody : drawerItemBody;
    els.drawerBody.replaceChildren(...builder(node));
  }

  function openDrawer(kind, key) {
    if (!kind || !key) return;
    if (!drawerState) drawerReturnFocus = document.activeElement;
    drawerState = { kind, key };
    drawerSignature = "";
    els.drawerRoot.hidden = false;
    renderDrawer();
    // The next frame starts the slide, so opening does not jump into place.
    window.requestAnimationFrame(() => {
      els.drawerRoot.classList.add("drawer-open");
      els.drawerClose.focus({ preventScroll: true });
    });
  }

  function closeDrawer(options = {}) {
    if (!drawerState) return;
    drawerState = null;
    drawerSignature = "";
    els.drawerRoot.classList.remove("drawer-open");
    const focus = drawerReturnFocus;
    drawerReturnFocus = null;
    window.setTimeout(() => {
      if (!drawerState) els.drawerRoot.hidden = true;
    }, 240);
    if (!options.keepSelection && nearbyFilters.selected) {
      nearbyFilters.selected = null;
      render();
    }
    if (focus && document.contains(focus)) focus.focus({ preventScroll: true });
  }

  function adviceRail() {
    let rail = document.querySelector(".workspace > .advice-rail");
    if (rail) return rail;
    const workspace = document.querySelector(".workspace");
    const sidebar = workspace ? workspace.querySelector(":scope > .sidebar") : null;
    const main = workspace ? workspace.querySelector(":scope > .main-panel") : null;
    if (!workspace || !main) return null;
    rail = element("aside", "advice-rail");
    rail.setAttribute("aria-label", "建议");
    // Left of the content, between the slim nav and the panels the reader scans.
    if (sidebar) sidebar.after(rail);
    else workspace.insertBefore(rail, main);
    workspace.classList.add("has-advice");
    return rail;
  }

  function adviceBasisText(value) {
    if (!Array.isArray(value)) return "";
    return value.map((entry) => cleanText(entry)).filter(Boolean).join(" · ");
  }

  function adviceItemNode(item) {
    const warn = cleanText(item.level) === "warn";
    const article = element("article", `advice-item ${warn ? "advice-warn" : "advice-info"}`);
    article.append(element("div", "advice-item-title", cleanText(item.title) || "建议"));
    const text = cleanText(item.text);
    if (text) article.append(element("p", "advice-item-text", text));
    const sourceKey = cleanText(item.source) === "model" ? "model" : cleanText(item.source) === "rules" ? "rules" : "";
    const basis = adviceBasisText(item.basis);
    if (sourceKey || basis) {
      const line = element("div", "advice-item-basis");
      if (sourceKey) line.append(element("span", `advice-source advice-source-${sourceKey}`, ADVICE_SOURCE_LABELS[sourceKey]));
      if (basis) line.append(element("span", "advice-basis-text", basis));
      article.append(line);
    }
    return article;
  }

  // The summary is built off the request thread, so the first answer arrives a
  // few seconds after the page opens. Ask again while it is still loading, and
  // stop as soon as it is not; the server answers from the finished result.
  const advicePoll = { timer: 0, tries: 0 };

  function pollAdvice() {
    if (advicePoll.timer) return;
    // The server can make two 20-second attempts with a short retry delay.
    if (advicePoll.tries >= 24) return;
    advicePoll.timer = window.setTimeout(() => {
      advicePoll.timer = 0;
      advicePoll.tries += 1;
      refresh();
    }, 2000);
  }

  function stopAdvicePoll() {
    if (advicePoll.timer) window.clearTimeout(advicePoll.timer);
    advicePoll.timer = 0;
  }

  function renderAdviceRail(view) {
    const rail = adviceRail();
    if (!rail) return;
    const advice = view && view.advice && typeof view.advice === "object" ? view.advice : null;
    const workspace = rail.parentElement;
    if (workspace) workspace.classList.toggle("has-advice", Boolean(advice));
    // A repeated loading packet still needs to schedule the next refresh.
    if (advice?.status === "loading") pollAdvice();
    else { stopAdvicePoll(); advicePoll.tries = 0; }
    const signature = signatureOf(advice);
    if (signature === adviceSignature) return;
    adviceSignature = signature;
    if (!advice) {
      rail.replaceChildren();
      rail.hidden = true;
      return;
    }
    rail.hidden = false;

    const status = cleanText(advice.status) || "ok";
    const items = arrayAt(advice, "items").filter((item) => item && typeof item === "object");
    const panel = element("section", "panel-card advice-panel");
    const heading = element("div", "panel-heading");
    heading.append(element("h2", "", cleanText(advice.title) || "建议"));
    if (status === "ok" && items.length) heading.append(element("span", "panel-count", `${items.length} 条`));
    const ageLabel = cleanText(advice.age_label);
    if (status === "ok" && ageLabel) heading.append(element("span", "advice-age", ageLabel));

    const content = element("div", "panel-content");

    if (status === "ok" && items.length) {
      const list = element("div", "advice-list");
      for (const item of items) list.append(adviceItemNode(item));
      content.append(list);
    } else if (status === "empty") {
      const empty = element("div", "section-empty advice-empty");
      empty.append(element("span", "", cleanText(advice.message) || "暂无值得提醒的事"));
      content.append(empty);
    } else if (status === "loading") {
      content.append(element("p", "advice-loading", "正在整理建议…"));
    } else if (status === "unavailable") {
      const block = element("div", "section-empty advice-unavailable");
      block.append(element("span", "", cleanText(advice.message) || "建议暂时不可用"));
      content.append(block);
    }

    const note = cleanText(advice.note);
    if (note) content.append(element("p", "advice-note", note));

    panel.append(heading, content);
    rail.replaceChildren(panel);
  }

  function renderContent() {
    // The page gets a push about once a second.  Two thirds of them carry the
    // same view as the last one (the item panel, the roster); rebuilding the
    // grid for those costs a full layout and drops focus, so a signature of
    // everything the content depends on decides whether to touch the DOM at all.
    const signature = signatureOf([requestError, transportState, loading,
      currentPacket ? 1 : 0, contentSignatureFor(currentView()), nearbyFilters, listSearch, listPages]);
    if (signature === contentSignature) return;
    contentSignature = signature;
    els.contentArea.replaceChildren();
    if (requestError) {
      els.contentArea.append(makeCard("暂时无法读取记录", requestError, "error-card"));
      return;
    }
    if (!currentPacket) {
      if (transportState !== "connected") {
        els.contentArea.append(makeCard("正在重新连接", "连接恢复后会重新读取状态；已清除上一次的实时信息。"));
      } else if (loading) {
        const card = element("div", "loading-card");
        card.append(element("span", "loader", ""), element("span", "", "正在读取游戏状态…"));
        els.contentArea.append(card);
      } else {
        els.contentArea.append(makeCard("暂无游戏记录", "选择当前游戏或一份历史记录后查看。"));
      }
      return;
    }

    const view = currentView();
    if (!view) {
      els.contentArea.append(makeCard("暂时无法显示记录", "请重新获取游戏状态。", "error-card"));
      return;
    }

    const characters = arrayAt(view, "characters");
    const nearby = arrayAt(view, "nearby");
    const nearbyItems = view.nearby_items && typeof view.nearby_items === "object" ? view.nearby_items : null;
    const items = arrayAt(view, "items");
    const quests = arrayAt(view, "quests");
    const summary = arrayAt(view, "summary");
    let sections = 0;
    const fighting = inCombat(view);
    const nearbyGroupsHere = nearbyGroups(nearby);
    if (characters.length) { renderCharacterPanel(els.contentArea, "队伍角色", characters); sections += 1; }
    // Enemies first, then what is on the ground, then the bystanders: the party is
    // what the reader acts with, the loot is what they walk to, and the neutral
    // characters only say who is standing around.
    sections += renderNearbyFaction(els.contentArea, "enemy", nearbyGroupsHere.enemy, fighting);
    if (nearbyItems) sections += renderNearbyItems(els.contentArea, nearbyItems);
    sections += renderNearbyFaction(els.contentArea, "neutral", nearbyGroupsHere.neutral, fighting);
    if (items.length || view.kind === "inventory") { renderInventory(els.contentArea, items); sections += 1; }
    if (quests.length || view.kind === "quests") { renderQuests(els.contentArea, quests); sections += 1; }
    const beforeSummary = els.contentArea.childElementCount;
    renderSummary(els.contentArea, summary);
    if (els.contentArea.childElementCount > beforeSummary) sections += 1;

    if (!sections) {
      const message = cleanText(view.empty_message) || "这份记录中暂无可显示的游戏信息。";
      const card = makeCard(isHistorical(view) ? "这份记录暂无可展示的信息" : "等待读取游戏状态", message);
      if (!isHistorical(view)) {
        const recent = sourceChoices.find((source) => source.available && source.category === "人物状态")
          || sourceChoices.find((source) => source.available);
        if (SHOW_RECORDS && recent) {
          const button = element("button", "button", "查看最近记录");
          button.type = "button";
          button.addEventListener("click", () => chooseSource(recent.id));
          card.append(button);
        }
      }
      els.contentArea.append(card);
    }

    // What the presenter read, and how fresh it is, belongs in a quiet footnote:
    // it is a fact about the data, not a warning about the page.
    const notice = cleanText(view.notice);
    if (notice) els.contentArea.append(element("p", "fact-footnote", notice));
  }

  function preserveFocus(renderPage) {
    const active = document.activeElement;
    const focus = active && active !== document.body ? {
      id: active.id || "",
      view: active.dataset ? active.dataset.view || "" : "",
      source: active.dataset ? active.dataset.sourceId || "" : "",
      start: typeof active.selectionStart === "number" ? active.selectionStart : null,
      end: typeof active.selectionEnd === "number" ? active.selectionEnd : null
    } : null;
    renderPage();
    if (!focus) return;
    let target = focus.id ? $(focus.id) : null;
    if (!target && focus.view) target = els.sourceNav.querySelector(`[data-view="${focus.view}"]`);
    if (!target && focus.source) {
      target = Array.from(els.sourceNav.querySelectorAll("[data-source-id]"))
        .find((node) => node.dataset.sourceId === focus.source) || null;
    }
    if (target && document.activeElement !== target) target.focus({ preventScroll: true });
    if (target && focus.start !== null && typeof target.setSelectionRange === "function") {
      try { target.setSelectionRange(focus.start, focus.end); } catch { /* Unsupported controls have no text selection. */ }
    }
  }

  function render() {
    const view = currentView();
    // One class on the body switches the whole palette; the colours themselves
    // are CSS variables, so nothing here touches a single colour value.
    document.body.classList.toggle("theme-combat", inCombat(view));
    document.body.dataset.combat = view && view.combat && view.combat.known === true
      ? (inCombat(view) ? "fighting" : "calm") : "unknown";
    els.buildStamp.textContent = ` · ${BUILD}`;
    els.buildStamp.title = `页面构建 ${BUILD}；服务器上的脚本变了会自动重新加载`;
    preserveFocus(() => {
      updateSessionSelect();
      els.sessionHint.textContent = currentPacket ? "可浏览这次冒险的已读记录" : "正在连接助手";
      renderSourceList();
      renderMode();
      renderHeading();
      renderContent();
      renderAdviceRail(currentView());
      els.contentArea.setAttribute("aria-busy", String(loading));
      els.transportBadge.className = `connection-badge transport-${transportState}`;
      els.transportLabel.textContent = transportState === "connected"
        ? "助手已连接"
        : transportState === "connecting" ? "正在连接助手" : "正在重新连接助手";
      els.refreshButton.disabled = transportState !== "connected" || !socket || socket.readyState !== WebSocket.OPEN || toastlessBusy;
      els.refreshButton.classList.toggle("refreshing", toastlessBusy);
    });
    // The drawer reads the same view, so it is refreshed after the content and
    // only when its own node changed; an open drawer never flickers on a push.
    renderDrawer();
  }

  function sendSelection() {
    nonce += 1;
    requestError = "";
    currentPacket = null;
    loading = true;
    const message = { type: "select", nonce, session: selectedSession, source: selectedSource };
    if (socket && socket.readyState === WebSocket.OPEN) {
      try { socket.send(JSON.stringify(message)); }
      catch { transportState = "reconnecting"; }
    }
    render();
  }

  function resetListBrowse() {
    listSearch.inventory = "";
    listSearch.quests = "";
    listPages.inventory = 0;
    listPages.quests = 0;
  }

  function chooseSource(sourceId) {
    if (selectedSource === sourceId) return;
    selectedSource = sourceId;
    resetListBrowse();
    sendSelection();
  }

  function scheduleReconnect() {
    if (reconnectTimer) return;
    const delay = reconnectDelay;
    reconnectDelay = Math.min(reconnectDelay * 2, 15000);
    reconnectTimer = window.setTimeout(() => {
      reconnectTimer = 0;
      connect();
    }, delay);
  }

  function connect() {
    if (socket && (socket.readyState === WebSocket.OPEN || socket.readyState === WebSocket.CONNECTING)) return;
    transportState = socketGeneration ? "reconnecting" : "connecting";
    requestError = "";
    currentPacket = null;
    loading = true;
    const generation = ++socketGeneration;
    const scheme = window.location.protocol === "https:" ? "wss:" : "ws:";
    let nextSocket;
    try {
      nextSocket = new WebSocket(`${scheme}//${window.location.host}/ws`);
    } catch {
      transportState = "reconnecting";
      render();
      scheduleReconnect();
      return;
    }
    socket = nextSocket;
    render();

    nextSocket.addEventListener("open", () => {
      if (generation !== socketGeneration || socket !== nextSocket) return;
      transportState = "connected";
      reconnectDelay = 500;
      requestError = "";
      sendSelection();
    });
    nextSocket.addEventListener("message", (event) => {
      if (generation !== socketGeneration || socket !== nextSocket) return;
      let packet;
      try { packet = JSON.parse(event.data); }
      catch {
        currentPacket = null;
        requestError = "收到无法读取的游戏状态，请重新获取。";
        loading = false;
        render();
        return;
      }
      if (!packet || typeof packet !== "object" || packet.nonce !== nonce) return;
      if (packet.type === "error") {
        currentPacket = null;
        requestError = cleanText(packet.message) || "无法读取所选记录。";
        loading = false;
        toastlessBusy = false;
        render();
        return;
      }
      if (packet.type !== "update" || !packet.view || typeof packet.view !== "object") return;
      currentPacket = packet;
      sessionChoices = Array.isArray(packet.sessions) ? packet.sessions : [];
      sourceChoices = Array.isArray(packet.sources) ? packet.sources : [];
      requestError = "";
      loading = false;
      toastlessBusy = false;
      render();
    });
    nextSocket.addEventListener("error", () => {
      if (generation !== socketGeneration || socket !== nextSocket) return;
      currentPacket = null;
      loading = false;
      transportState = "reconnecting";
      render();
    });
    nextSocket.addEventListener("close", () => {
      if (generation !== socketGeneration || socket !== nextSocket) return;
      socket = null;
      currentPacket = null;
      loading = false;
      toastlessBusy = false;
      transportState = "reconnecting";
      render();
      scheduleReconnect();
    });
  }

  function refresh() {
    if (!socket || socket.readyState !== WebSocket.OPEN) return;
    nonce += 1;
    requestError = "";
    toastlessBusy = true;
    loading = true;
    try {
      socket.send(JSON.stringify({ type: "refresh", nonce }));
    } catch {
      toastlessBusy = false;
      currentPacket = null;
      transportState = "reconnecting";
    }
    render();
  }

  els.sessionSelect.addEventListener("change", () => {
    selectedSession = els.sessionSelect.value || null;
    selectedSource = null;
    sourceChoices = [];
    sessionSignature = "";
    resetListBrowse();
    sendSelection();
  });
  els.refreshButton.addEventListener("click", refresh);
  els.drawerClose.addEventListener("click", () => closeDrawer());
  els.drawerBackdrop.addEventListener("click", () => closeDrawer());
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && drawerState) {
      event.preventDefault();
      closeDrawer();
    }
  });

  // A tab left open for hours runs the script it started with, however new the
  // file on disk is.  Compare the stamp in the served file with the one this
  // script was built from; a mismatch means the page is one publish behind.
  let buildCheckedAt = 0;
  function checkBuild(force) {
    const now = Date.now();
    if (!force && now - buildCheckedAt < 30000) return;
    buildCheckedAt = now;
    fetch("/app.js", { cache: "no-store" }).then((response) => {
      if (!response.ok) return "";
      return response.text();
    }).then((text) => {
      const match = text.match(/const BUILD = "([^"]+)";/);
      if (match && match[1] !== BUILD) window.location.reload();
    }).catch(() => { /* offline: the reconnect banner already says so */ });
  }
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") checkBuild(true);
  });
  window.setInterval(() => {
    if (document.visibilityState === "visible") checkBuild(false);
  }, 60000);
  window.setTimeout(() => checkBuild(true), 4000);

  connect();
})();
