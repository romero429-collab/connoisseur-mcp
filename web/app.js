/* Connoisseur AI V2 — Zero-Trust Split-Screen Commercial SPA
 * Security Invariant: 100% DOM node construction (document.createElement / textContent).
 * Zero raw HTML string injection anywhere in this file.
 */

(function () {
  "use strict";

  const SVG_NS = "http://www.w3.org/2000/svg";
  const HEX_COLOR_RE = /^#[0-9a-fA-F]{3,8}$/;

  const state = {
    tenantSlug: "",
    config: null,
    providerLabel: "Instant Demo Concierge",
    venues: [],
    selectedPrices: new Set(),
    selectedDietary: new Set(),
    selectedRegion: "",
    sortBy: "relevance",
    viewMode: "split",
    sessionState: null,
    streaming: false,
    leafletMap: null,
    leafletMarkers: new Map(),
    tileErrorCount: 0,
    activeDrawerVenue: null,
  };

  // DOM Element References
  const el = {
    brandMonogram: document.getElementById("brandMonogram"),
    brandTitle: document.getElementById("brandTitle"),
    brandTagline: document.getElementById("brandTagline"),
    modeBadge: document.getElementById("modeBadge"),
    liveStatusText: document.getElementById("liveStatusText"),
    modeSwitcherWrap: document.getElementById("modeSwitcherWrap"),
    tenantSwitcher: document.getElementById("tenantSwitcher"),
    priceChips: document.getElementById("priceChips"),
    dietaryChips: document.getElementById("dietaryChips"),
    regionSelect: document.getElementById("regionSelect"),
    resetFiltersBtn: document.getElementById("resetFiltersBtn"),
    filterSpeedBadge: document.getElementById("filterSpeedBadge"),
    paneChat: document.getElementById("paneChat"),
    paneExplore: document.getElementById("paneExplore"),
    conciergeSub: document.getElementById("conciergeSub"),
    newChatBtn: document.getElementById("newChatBtn"),
    appliedFiltersBar: document.getElementById("appliedFiltersBar"),
    chatMessages: document.getElementById("chatMessages"),
    chatForm: document.getElementById("chatForm"),
    chatInput: document.getElementById("chatInput"),
    chatSendBtn: document.getElementById("chatSendBtn"),
    exploreHeading: document.getElementById("exploreHeading"),
    venueCountBadge: document.getElementById("venueCountBadge"),
    sortSelect: document.getElementById("sortSelect"),
    exploreBody: document.getElementById("exploreBody"),
    leafletMap: document.getElementById("leafletMap"),
    offlineMapFallback: document.getElementById("offlineMapFallback"),
    mapBanner: document.getElementById("mapBanner"),
    cardsGrid: document.getElementById("cardsGrid"),
    drawerBackdrop: document.getElementById("drawerBackdrop"),
    detailDrawer: document.getElementById("detailDrawer"),
    drawerEyebrow: document.getElementById("drawerEyebrow"),
    drawerTitle: document.getElementById("drawerTitle"),
    drawerContent: document.getElementById("drawerContent"),
    closeDrawerBtn: document.getElementById("closeDrawerBtn"),
    drawerReserveBtn: document.getElementById("drawerReserveBtn"),
    modalBackdrop: document.getElementById("modalBackdrop"),
    bookingModal: document.getElementById("bookingModal"),
    modalTitle: document.getElementById("modalTitle"),
    modalBody: document.getElementById("modalBody"),
    closeModalBtn: document.getElementById("closeModalBtn"),
  };

  function createNode(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function clearNode(node) {
    while (node.firstChild) {
      node.removeChild(node.firstChild);
    }
  }

  function generateUuid() {
    if (window.crypto && typeof window.crypto.randomUUID === "function") {
      return window.crypto.randomUUID();
    }
    return "idem-" + Date.now().toString(36) + "-" + Math.random().toString(36).slice(2, 10);
  }

  function parseInitialSlug() {
    const match = window.location.pathname.match(/^\/b\/([^/]+)/i);
    if (match && match[1]) {
      return decodeURIComponent(match[1]);
    }
    return "";
  }

  function buildHeaders(extra) {
    const headers = Object.assign({}, extra || {});
    if (state.tenantSlug && state.tenantSlug !== "public-discovery") {
      headers["X-Tenant-Slug"] = state.tenantSlug;
    }
    return headers;
  }

  // -------------------------------------------------------------------------
  // Theme & Config Loading
  // -------------------------------------------------------------------------

  function applyTheme(config) {
    const tenant = config.tenant || {};
    const theme = tenant.theme || {};
    const root = document.documentElement;

    const safeColor = (val) =>
      typeof val === "string" && HEX_COLOR_RE.test(val.trim()) ? val.trim() : null;

    const primaryColor = safeColor(theme.primary);
    const secondaryColor = safeColor(theme.secondary);
    const accentColor = safeColor(theme.accent);
    const surfaceColor = safeColor(theme.surface);
    const textColor = safeColor(theme.text);

    if (primaryColor) root.style.setProperty("--brand-primary", primaryColor);
    if (secondaryColor) root.style.setProperty("--brand-secondary", secondaryColor);
    if (accentColor) root.style.setProperty("--brand-accent", accentColor);
    if (surfaceColor) root.style.setProperty("--brand-surface", surfaceColor);
    if (textColor) root.style.setProperty("--brand-text", textColor);

    const displayName = tenant.name || "Connoisseur AI";
    el.brandTitle.textContent = displayName;
    el.brandMonogram.textContent = displayName.trim().charAt(0).toUpperCase() || "C";
    el.brandTagline.textContent =
      theme.tagline || "Curated California Culinary Discovery & Vibe Concierge";
    document.title = displayName + " — Editorial Concierge";

    const isBrand = tenant.mode === "brand";
    el.modeBadge.textContent = isBrand ? "Dedicated Brand Mode" : "Full Agent Discovery";
    el.modeBadge.className = "mode-badge " + (isBrand ? "mode-brand" : "mode-discovery");
    el.exploreHeading.textContent = isBrand ? displayName + " Locations" : "Curated Venues";
    el.conciergeSub.textContent = isBrand
      ? "Tenant-locked brand concierge · 0% competitor leak firewall"
      : "Grounded SQLite hybrid search · Zero-LLM filter sync";

    // Hide Mode Switcher when server enforces DEPLOYMENT_MODE=brand
    if (config.mode_locked === true || !Array.isArray(config.available_tenants)) {
      el.modeSwitcherWrap.classList.add("hidden");
    } else {
      el.modeSwitcherWrap.classList.remove("hidden");
      clearNode(el.tenantSwitcher);
      for (const item of config.available_tenants) {
        const opt = document.createElement("option");
        opt.value = item.slug;
        opt.textContent =
          item.mode === "discovery"
            ? "Connoisseur AI — Discovery"
            : item.name + " (Brand Mode)";
        if (item.slug === tenant.slug) {
          opt.selected = true;
        }
        el.tenantSwitcher.appendChild(opt);
      }
    }

    // Populate Region dropdown from facets
    const regions = (config.facets && config.facets.regions) || [];
    clearNode(el.regionSelect);
    const allOpt = document.createElement("option");
    allOpt.value = "";
    allOpt.textContent = "All Regions";
    el.regionSelect.appendChild(allOpt);
    for (const r of regions) {
      const opt = document.createElement("option");
      opt.value = r;
      opt.textContent = r;
      el.regionSelect.appendChild(opt);
    }
  }

  async function loadHealth() {
    try {
      const resp = await fetch("/api/v1/health");
      if (!resp.ok) return;
      const data = await resp.json();
      state.providerLabel =
        data.llm_provider === "demo"
          ? "Instant Demo Concierge"
          : String(data.llm_provider || "ready").toUpperCase();
      updateLiveStatusPill(state.venues.length || data.venue_count);
    } catch (_err) {
      el.liveStatusText.textContent = "Local Engine";
    }
  }

  function updateLiveStatusPill(count) {
    const noun = count === 1 ? "Venue" : "Venues";
    el.liveStatusText.textContent = count + " " + noun + " · " + state.providerLabel;
  }

  async function loadConfigAndInit() {
    const configUrl =
      state.tenantSlug && state.tenantSlug !== "public-discovery"
        ? "/b/" + encodeURIComponent(state.tenantSlug) + "/api/v1/config"
        : "/api/v1/config";
    const resp = await fetch(configUrl, { headers: buildHeaders() });
    if (!resp.ok) {
      throw new Error("Unable to load configuration (" + resp.status + ")");
    }
    state.config = await resp.json();
    state.tenantSlug = (state.config.tenant && state.config.tenant.slug) || "public-discovery";
    applyTheme(state.config);
    resetConversation();
    await fetchFilteredVenues();
  }

  // -------------------------------------------------------------------------
  // Zero-LLM Instant Filter Queries (GET /api/v1/venues)
  // -------------------------------------------------------------------------

  async function fetchFilteredVenues() {
    const params = new URLSearchParams();
    if (state.selectedPrices.size > 0) {
      params.set("price", Array.from(state.selectedPrices).join(","));
    }
    if (state.selectedDietary.size > 0) {
      params.set("dietary", Array.from(state.selectedDietary).join(","));
    }
    if (state.selectedRegion) {
      params.set("region", state.selectedRegion);
    }
    params.set("sort_by", state.sortBy);
    params.set("limit", "20");

    const t0 = performance.now();
    const resp = await fetch("/api/v1/venues?" + params.toString(), {
      headers: buildHeaders(),
    });
    if (!resp.ok) return;
    const data = await resp.json();
    const elapsed = Math.max(1, Math.round(data.elapsed_ms || performance.now() - t0));
    el.filterSpeedBadge.textContent = "Zero-LLM · " + elapsed + " ms";
    state.venues = Array.isArray(data.venues) ? data.venues : [];
    updateLiveStatusPill(state.venues.length);
    renderVenues(state.venues);
    renderMap(state.venues);
  }

  // -------------------------------------------------------------------------
  // Safe Editorial Markdown-Lite Renderer (Zero raw HTML injection)
  // -------------------------------------------------------------------------

  function appendFormattedInline(parent, text) {
    const regex = /(\*\*[^*]+\*\*|\*[^*]+\*)/g;
    let lastIndex = 0;
    let match;
    while ((match = regex.exec(text)) !== null) {
      if (match.index > lastIndex) {
        parent.appendChild(document.createTextNode(text.slice(lastIndex, match.index)));
      }
      const token = match[0];
      if (token.startsWith("**") && token.endsWith("**")) {
        const strong = document.createElement("strong");
        strong.textContent = token.slice(2, -2);
        parent.appendChild(strong);
      } else if (token.startsWith("*") && token.endsWith("*")) {
        const em = document.createElement("em");
        em.textContent = token.slice(1, -1);
        parent.appendChild(em);
      }
      lastIndex = regex.lastIndex;
    }
    if (lastIndex < text.length) {
      parent.appendChild(document.createTextNode(text.slice(lastIndex)));
    }
  }

  function renderRichTextInto(container, rawText) {
    clearNode(container);
    const lines = String(rawText || "").split("\n");
    let currentList = null;

    for (const rawLine of lines) {
      const line = rawLine.trim();
      if (!line) {
        currentList = null;
        continue;
      }
      if (line.startsWith("### ")) {
        currentList = null;
        const h3 = document.createElement("h3");
        h3.textContent = line.slice(4);
        container.appendChild(h3);
      } else if (line.startsWith("- ")) {
        if (!currentList) {
          currentList = document.createElement("ul");
          container.appendChild(currentList);
        }
        const li = document.createElement("li");
        appendFormattedInline(li, line.slice(2));
        currentList.appendChild(li);
      } else {
        currentList = null;
        const p = document.createElement("p");
        appendFormattedInline(p, line);
        container.appendChild(p);
      }
    }
  }

  // -------------------------------------------------------------------------
  // Zone 2: Editorial Concierge Chat & Two-Stage SSE Consumer
  // -------------------------------------------------------------------------

  function resetConversation() {
    state.sessionState = null;
    clearNode(el.chatMessages);
    el.appliedFiltersBar.classList.add("hidden");
    clearNode(el.appliedFiltersBar);

    const tenant = (state.config && state.config.tenant) || {};
    const prompts = (state.config && state.config.quick_start_prompts) || [];

    const card = createNode("div", "welcome-card");
    card.appendChild(
      createNode(
        "p",
        "welcome-eyebrow",
        tenant.mode === "brand" ? "Dedicated Brand Concierge" : "California Editorial Discovery"
      )
    );
    card.appendChild(
      createNode("h3", "welcome-title", "Welcome to " + (tenant.name || "Connoisseur AI"))
    );
    card.appendChild(
      createNode(
        "p",
        "welcome-body",
        tenant.persona ||
          "Describe a dining mood, budget, dietary requirement, or table reservation request."
      )
    );

    const promptWrap = createNode("div", "quick-prompts");
    for (const promptText of prompts.slice(0, 3)) {
      const btn = createNode("button", "quick-prompt-btn", promptText);
      btn.type = "button";
      btn.addEventListener("click", () => sendChatMessage(promptText));
      promptWrap.appendChild(btn);
    }
    card.appendChild(promptWrap);
    el.chatMessages.appendChild(card);
  }

  function renderAppliedFilters(applied) {
    clearNode(el.appliedFiltersBar);
    if (!applied || typeof applied !== "object") {
      el.appliedFiltersBar.classList.add("hidden");
      return;
    }
    const pills = [];
    if (Array.isArray(applied.price_tiers) && applied.price_tiers.length) {
      pills.push("Price: " + applied.price_tiers.join(" / "));
    }
    if (applied.region) pills.push("Region: " + applied.region);
    if (applied.city) pills.push("City: " + applied.city);
    if (Array.isArray(applied.dietary_required) && applied.dietary_required.length) {
      pills.push("Dietary: " + applied.dietary_required.map((d) => d.replace(/_/g, " ")).join(", "));
    }
    if (Array.isArray(applied.allergen_exclude) && applied.allergen_exclude.length) {
      pills.push("Safe for: " + applied.allergen_exclude.join(", "));
    }
    if (applied.radius_km) pills.push("Within " + applied.radius_km + " km");

    if (pills.length === 0) {
      el.appliedFiltersBar.classList.add("hidden");
      return;
    }
    el.appliedFiltersBar.appendChild(createNode("span", "filter-label", "Active:"));
    for (const text of pills) {
      el.appliedFiltersBar.appendChild(createNode("span", "constraint-pill", text));
    }
    el.appliedFiltersBar.classList.remove("hidden");
  }

  function appendUserBubble(text) {
    const row = createNode("div", "msg-row msg-user");
    row.appendChild(createNode("div", "msg-bubble", text));
    el.chatMessages.appendChild(row);
    el.chatMessages.scrollTop = el.chatMessages.scrollHeight;
  }

  function createAssistantBubble() {
    const row = createNode("div", "msg-row msg-assistant");
    const bubble = createNode("div", "msg-bubble", "Searching curated catalog…");
    const meta = createNode("div", "msg-meta", "");
    row.appendChild(bubble);
    row.appendChild(meta);
    el.chatMessages.appendChild(row);
    el.chatMessages.scrollTop = el.chatMessages.scrollHeight;
    return { row, bubble, meta };
  }

  function buildElicitationCard(draft, onDoneCallback) {
    const card = createNode("div", "elicitation-card");
    const badge = createNode("span", "elic-badge", "Unconfirmed Draft Hold · 10 Min TTL");
    const title = createNode("h4", "elic-title", draft.venue_name || "Table Hold");
    const details = createNode(
      "p",
      "elic-details",
      "Party of " +
        draft.party_size +
        " · " +
        (draft.requested_at || draft.date_iso + " " + draft.time_slot)
    );

    const fields = createNode("div", "elic-fields");
    const nameGroup = createNode("div", "field-group");
    nameGroup.appendChild(createNode("label", "field-label", "Guest Name"));
    const nameInput = createNode("input", "field-input");
    nameInput.type = "text";
    nameInput.maxLength = 120;
    nameInput.placeholder = "Your full name";
    nameInput.value = draft.guest_name || "";
    nameGroup.appendChild(nameInput);

    const dietGroup = createNode("div", "field-group");
    dietGroup.appendChild(createNode("label", "field-label", "Dietary / Allergy Notes"));
    const dietInput = createNode("input", "field-input");
    dietInput.type = "text";
    dietInput.maxLength = 500;
    dietInput.placeholder = "e.g. Gluten-free, shellfish allergy";
    dietInput.value = draft.dietary_notes || "";
    dietGroup.appendChild(dietInput);

    fields.appendChild(nameGroup);
    fields.appendChild(dietGroup);

    const policy = createNode(
      "p",
      "elic-policy",
      "Policy: " + (draft.cancellation_policy || draft.booking_policy || "Standard venue policy.")
    );

    const actions = createNode("div", "elic-actions");
    const confirmBtn = createNode("button", "primary-btn", "Confirm Reservation");
    confirmBtn.type = "button";
    const cancelBtn = createNode("button", "secondary-btn", "Cancel");
    cancelBtn.type = "button";
    const errorBox = createNode("div", "elic-error hidden", "");

    actions.appendChild(confirmBtn);
    actions.appendChild(cancelBtn);

    card.appendChild(badge);
    card.appendChild(title);
    card.appendChild(details);
    card.appendChild(fields);
    card.appendChild(policy);
    card.appendChild(actions);
    card.appendChild(errorBox);

    const idempotencyKey = generateUuid();

    cancelBtn.addEventListener("click", () => {
      badge.textContent = "Draft Cancelled";
      confirmBtn.disabled = true;
      cancelBtn.disabled = true;
      details.textContent = "Hold discarded. No reservation was confirmed.";
      if (onDoneCallback) onDoneCallback(null);
    });

    confirmBtn.addEventListener("click", async () => {
      confirmBtn.disabled = true;
      confirmBtn.textContent = "Confirming…";
      errorBox.classList.add("hidden");
      try {
        const resp = await fetch("/api/v1/reservations/confirm", {
          method: "POST",
          headers: buildHeaders({ "Content-Type": "application/json" }),
          body: JSON.stringify({
            draft_id: draft.draft_id,
            confirmation_token: draft.confirmation_token,
            idempotency_key: idempotencyKey,
            guest_name: nameInput.value.trim() || "Valued Guest",
            dietary_notes: dietInput.value.trim(),
          }),
        });
        const data = await resp.json();
        if (!resp.ok) {
          throw new Error(data.detail || "Unable to confirm reservation.");
        }
        // Transform into Confirmed Reservation Pass
        card.classList.add("confirmed-pass");
        clearNode(card);
        card.appendChild(createNode("span", "elic-badge", "Confirmed Reservation Pass"));
        card.appendChild(createNode("h4", "elic-title", data.venue_name));
        card.appendChild(
          createNode(
            "p",
            "elic-details",
            "Confirmation Code: " +
              data.confirmation_code +
              " · Party of " +
              data.party_size +
              " · " +
              data.date_iso +
              " at " +
              data.time_slot
          )
        );
        card.appendChild(
          createNode(
            "p",
            "elic-policy",
            "Guest: " +
              data.guest_name +
              (data.dietary_notes ? " | Notes: " + data.dietary_notes : "") +
              " — " +
              data.cancellation_policy
          )
        );
        if (onDoneCallback) onDoneCallback(data);
      } catch (err) {
        confirmBtn.disabled = false;
        confirmBtn.textContent = "Confirm Reservation";
        errorBox.textContent = err.message || "Confirmation failed.";
        errorBox.classList.remove("hidden");
      }
    });

    return card;
  }

  async function sendChatMessage(rawMessage) {
    const message = String(rawMessage || "").trim();
    if (!message || state.streaming) return;

    state.streaming = true;
    el.chatSendBtn.disabled = true;
    el.chatInput.value = "";
    appendUserBubble(message);
    const { bubble, meta } = createAssistantBubble();

    let accumulatedText = "";

    try {
      const payload = {
        message: message,
        session_state: state.sessionState,
      };
      const uiFilters = {};
      if (state.selectedPrices.size > 0) {
        uiFilters.price_tiers = Array.from(state.selectedPrices);
      }
      if (state.selectedDietary.size > 0) {
        uiFilters.dietary_required = Array.from(state.selectedDietary);
      }
      if (state.selectedRegion) {
        uiFilters.region = state.selectedRegion;
      }
      if (Object.keys(uiFilters).length > 0) {
        payload.filters = uiFilters;
      }

      const resp = await fetch("/api/v1/chat/stream", {
        method: "POST",
        headers: buildHeaders({ "Content-Type": "application/json" }),
        body: JSON.stringify(payload),
      });
      if (!resp.ok || !resp.body) {
        throw new Error("Concierge request failed (" + resp.status + ").");
      }

      const reader = resp.body.getReader();
      const decoder = new TextDecoder("utf-8");
      let buffer = "";

      while (true) {
        const chunk = await reader.read();
        if (chunk.done) break;
        buffer += decoder.decode(chunk.value, { stream: true });

        let boundary;
        while ((boundary = buffer.indexOf("\n\n")) !== -1) {
          const block = buffer.slice(0, boundary).trim();
          buffer = buffer.slice(boundary + 2);
          if (!block) continue;

          let eventName = "";
          const dataLines = [];
          for (const line of block.split("\n")) {
            if (line.startsWith("event:")) {
              eventName = line.slice(6).trim();
            } else if (line.startsWith("data:")) {
              dataLines.push(line.slice(5).trim());
            }
          }
          if (!eventName || dataLines.length === 0) continue;

          let data;
          try {
            data = JSON.parse(dataLines.join("\n"));
          } catch (_parseErr) {
            continue;
          }

          if (eventName === "cards") {
            renderAppliedFilters(data.applied_filters);
            if (Array.isArray(data.venues) && data.venues.length > 0) {
              state.venues = data.venues;
              renderVenues(state.venues);
              renderMap(state.venues);
            }
          } else if (eventName === "token") {
            accumulatedText += data.delta || "";
            renderRichTextInto(bubble, accumulatedText);
            el.chatMessages.scrollTop = el.chatMessages.scrollHeight;
          } else if (eventName === "elicitation") {
            const elicRow = createNode("div", "msg-row msg-assistant");
            elicRow.appendChild(buildElicitationCard(data));
            el.chatMessages.appendChild(elicRow);
            el.chatMessages.scrollTop = el.chatMessages.scrollHeight;
          } else if (eventName === "error") {
            bubble.textContent = (data && data.detail) || "Concierge stream interrupted. Please retry.";
          } else if (eventName === "done") {
            if (data.session_state) {
              state.sessionState = data.session_state;
            }
            const totalMs = data.timings_ms && data.timings_ms.total ? data.timings_ms.total : 0;
            const prov = data.provider || "demo";
            const guardNote = data.leak_guard_triggered ? " · Brand Guard Active" : "";
            const cacheNote = data.cache_hit ? " · Cached" : "";
            meta.textContent = prov + " · " + Math.round(totalMs) + " ms" + guardNote + cacheNote;
          }
        }
      }
    } catch (err) {
      bubble.textContent = err.message || "Unable to contact concierge right now.";
    } finally {
      state.streaming = false;
      el.chatSendBtn.disabled = false;
      el.chatInput.focus();
    }
  }

  // -------------------------------------------------------------------------
  // Zone 3: Rich Venue Cards & Bidirectional Map Sync
  // -------------------------------------------------------------------------

  function highlightVenue(venueId, active) {
    const cards = el.cardsGrid.querySelectorAll(".venue-card");
    for (const card of cards) {
      if (card.dataset.venueId === venueId) {
        card.classList.toggle("highlighted", active);
      }
    }
    const marker = state.leafletMarkers.get(venueId);
    if (marker && typeof marker.setStyle === "function") {
      marker.setStyle({
        radius: active ? 11 : 8,
        weight: active ? 3 : 2,
      });
    }
    const svgPins = el.offlineMapFallback.querySelectorAll("[data-venue-id]");
    for (const pin of svgPins) {
      if (pin.getAttribute("data-venue-id") === venueId) {
        pin.setAttribute("r", active ? "10" : "7");
      }
    }
  }

  function renderVenues(venues) {
    clearNode(el.cardsGrid);
    el.venueCountBadge.textContent =
      venues.length + (venues.length === 1 ? " venue" : " venues");

    if (!venues.length) {
      const empty = createNode("div", "empty-state");
      empty.appendChild(createNode("h3", "drawer-section-title", "No Matching Venues"));
      empty.appendChild(
        createNode(
          "p",
          "",
          "Try clearing a price tier or dietary filter to explore more dining rooms."
        )
      );
      el.cardsGrid.appendChild(empty);
      return;
    }

    for (const venue of venues) {
      const card = createNode("article", "venue-card");
      card.dataset.venueId = venue.venue_id;

      const top = createNode("div", "card-top");
      const titleBox = createNode("div");
      titleBox.appendChild(createNode("h3", "card-name", venue.name));
      const locParts = [venue.neighborhood, venue.city].filter(Boolean).join(" · ");
      const distStr =
        typeof venue.distance_km === "number" ? " · " + venue.distance_km.toFixed(1) + " km" : "";
      titleBox.appendChild(createNode("p", "card-loc", locParts + distStr));

      const badges = createNode("div", "card-badges");
      badges.appendChild(createNode("span", "price-badge", venue.price_tier || "$$$"));
      badges.appendChild(createNode("span", "rating-badge", "★ " + Number(venue.rating || 4.7).toFixed(1)));

      top.appendChild(titleBox);
      top.appendChild(badges);
      card.appendChild(top);

      card.appendChild(createNode("div", "card-cuisine", venue.cuisine || "California Dining"));
      card.appendChild(
        createNode("p", "card-excerpt", venue.narrative_excerpt || venue.hours || "")
      );

      const pills = createNode("div", "pill-strip");
      for (const diet of (venue.dietary_options || []).slice(0, 3)) {
        pills.appendChild(createNode("span", "diet-pill", diet.replace(/_/g, " ")));
      }
      for (const vibe of (venue.vibes || []).slice(0, 3)) {
        pills.appendChild(createNode("span", "vibe-pill", vibe));
      }
      card.appendChild(pills);

      const actions = createNode("div", "card-actions");
      const detailBtn = createNode("button", "secondary-btn", "Details & Menu");
      detailBtn.type = "button";
      detailBtn.addEventListener("click", () => openVenueDrawer(venue.venue_id));

      const reserveBtn = createNode("button", "primary-btn", "Reserve Table");
      reserveBtn.type = "button";
      reserveBtn.addEventListener("click", () => openBookingModal(venue));

      actions.appendChild(detailBtn);
      actions.appendChild(reserveBtn);
      card.appendChild(actions);

      card.addEventListener("mouseenter", () => highlightVenue(venue.venue_id, true));
      card.addEventListener("mouseleave", () => highlightVenue(venue.venue_id, false));

      el.cardsGrid.appendChild(card);
    }
  }

  // -------------------------------------------------------------------------
  // Interactive Leaflet Map + Graceful Offline SVG Vector Map Fallback
  // -------------------------------------------------------------------------

  function renderOfflineVectorMap(venues, reasonText) {
    el.leafletMap.classList.add("hidden");
    el.offlineMapFallback.classList.remove("hidden");
    clearNode(el.offlineMapFallback);

    const svg = document.createElementNS(SVG_NS, "svg");
    svg.setAttribute("viewBox", "0 0 800 300");
    svg.setAttribute("width", "100%");
    svg.setAttribute("height", "100%");
    svg.setAttribute("preserveAspectRatio", "xMidYMid meet");

    // Subtle editorial graticule grid
    for (let x = 80; x < 800; x += 80) {
      const line = document.createElementNS(SVG_NS, "line");
      line.setAttribute("x1", String(x));
      line.setAttribute("y1", "0");
      line.setAttribute("x2", String(x));
      line.setAttribute("y2", "300");
      line.setAttribute("stroke", "rgba(28,25,23,0.06)");
      line.setAttribute("stroke-width", "1");
      svg.appendChild(line);
    }
    for (let y = 50; y < 300; y += 50) {
      const line = document.createElementNS(SVG_NS, "line");
      line.setAttribute("x1", "0");
      line.setAttribute("y1", String(y));
      line.setAttribute("x2", "800");
      line.setAttribute("y2", String(y));
      line.setAttribute("stroke", "rgba(28,25,23,0.06)");
      line.setAttribute("stroke-width", "1");
      svg.appendChild(line);
    }

    // Stylized California coastal contour accent
    const coast = document.createElementNS(SVG_NS, "path");
    coast.setAttribute(
      "d",
      "M 110 30 Q 170 95, 225 130 T 380 185 T 580 235 T 700 275"
    );
    coast.setAttribute("fill", "none");
    coast.setAttribute("stroke", "rgba(31,78,95,0.22)");
    coast.setAttribute("stroke-width", "3");
    coast.setAttribute("stroke-dasharray", "6 6");
    svg.appendChild(coast);

    const geoVenues = venues.filter(
      (v) => typeof v.lat === "number" && typeof v.lng === "number"
    );

    if (geoVenues.length > 0) {
      const lats = geoVenues.map((v) => v.lat);
      const lngs = geoVenues.map((v) => v.lng);
      const minLat = Math.min.apply(null, lats) - 0.35;
      const maxLat = Math.max.apply(null, lats) + 0.35;
      const minLng = Math.min.apply(null, lngs) - 0.45;
      const maxLng = Math.max.apply(null, lngs) + 0.45;

      const accent =
        getComputedStyle(document.documentElement).getPropertyValue("--brand-accent").trim() ||
        "#b45309";
      const primary =
        getComputedStyle(document.documentElement).getPropertyValue("--brand-primary").trim() ||
        "#1c1917";

      const placedLabels = [];
      const sortedGeo = geoVenues.slice().sort((a, b) => b.lat - a.lat || a.lng - b.lng);

      for (const v of sortedGeo) {
        const nx = (v.lng - minLng) / Math.max(0.01, maxLng - minLng);
        const ny = 1 - (v.lat - minLat) / Math.max(0.01, maxLat - minLat);
        const cx = 85 + nx * 620;
        const cy = 36 + ny * 224;

        const labelText = v.name + " (" + v.price_tier + ")";
        const estWidth = Math.max(70, labelText.length * 6.2);

        // Find a non-overlapping label anchor around (cx, cy)
        const candidates = [
          { lx: cx + 11, ly: cy + 4, anchor: "start" },
          { lx: cx - 11, ly: cy + 4, anchor: "end" },
          { lx: cx + 11, ly: cy - 13, anchor: "start" },
          { lx: cx - 11, ly: cy - 13, anchor: "end" },
          { lx: cx + 11, ly: cy + 20, anchor: "start" },
          { lx: cx - 11, ly: cy + 20, anchor: "end" },
          { lx: cx + 11, ly: cy - 28, anchor: "start" },
          { lx: cx - 11, ly: cy + 34, anchor: "end" },
        ];
        let chosen = candidates[0];
        for (const cand of candidates) {
          const boxLeft = cand.anchor === "start" ? cand.lx : cand.lx - estWidth;
          const boxRight = boxLeft + estWidth;
          const boxTop = cand.ly - 12;
          const boxBottom = cand.ly + 4;
          if (boxLeft < 8 || boxRight > 792 || boxTop < 10 || boxBottom > 290) {
            continue;
          }
          const collides = placedLabels.some(
            (b) => !(boxRight < b.left - 4 || boxLeft > b.right + 4 || boxBottom < b.top - 2 || boxTop > b.bottom + 2)
          );
          if (!collides) {
            chosen = cand;
            break;
          }
        }
        const finalLeft = chosen.anchor === "start" ? chosen.lx : chosen.lx - estWidth;
        placedLabels.push({
          left: finalLeft,
          right: finalLeft + estWidth,
          top: chosen.ly - 12,
          bottom: chosen.ly + 4,
        });

        const g = document.createElementNS(SVG_NS, "g");
        g.style.cursor = "pointer";

        if (Math.abs(chosen.ly - (cy + 4)) > 6) {
          const leader = document.createElementNS(SVG_NS, "line");
          leader.setAttribute("x1", cx.toFixed(1));
          leader.setAttribute("y1", cy.toFixed(1));
          leader.setAttribute("x2", chosen.lx.toFixed(1));
          leader.setAttribute("y2", (chosen.ly - 3).toFixed(1));
          leader.setAttribute("stroke", "rgba(28,25,23,0.28)");
          leader.setAttribute("stroke-width", "1");
          g.appendChild(leader);
        }

        const circle = document.createElementNS(SVG_NS, "circle");
        circle.setAttribute("cx", cx.toFixed(1));
        circle.setAttribute("cy", cy.toFixed(1));
        circle.setAttribute("r", "7");
        circle.setAttribute("fill", accent);
        circle.setAttribute("stroke", "#ffffff");
        circle.setAttribute("stroke-width", "2.2");
        circle.setAttribute("data-venue-id", v.venue_id);

        const label = document.createElementNS(SVG_NS, "text");
        label.setAttribute("x", chosen.lx.toFixed(1));
        label.setAttribute("y", chosen.ly.toFixed(1));
        label.setAttribute("text-anchor", chosen.anchor);
        label.setAttribute("fill", primary);
        label.setAttribute("font-size", "11");
        label.setAttribute("font-weight", "600");
        label.textContent = labelText;

        g.appendChild(circle);
        g.appendChild(label);

        g.addEventListener("mouseenter", () => highlightVenue(v.venue_id, true));
        g.addEventListener("mouseleave", () => highlightVenue(v.venue_id, false));
        g.addEventListener("click", () => openVenueDrawer(v.venue_id));

        svg.appendChild(g);
      }
    }

    el.offlineMapFallback.appendChild(svg);
    el.mapBanner.textContent = reasonText || "California Coordinate Map · Click any pin for details";
    el.mapBanner.classList.remove("hidden");
  }

  function renderMap(venues) {
    if (typeof window.L === "undefined") {
      renderOfflineVectorMap(venues, "Interactive Vector Map (Offline Tile Mode)");
      return;
    }

    el.offlineMapFallback.classList.add("hidden");
    el.leafletMap.classList.remove("hidden");

    if (!state.leafletMap) {
      state.leafletMap = window.L.map(el.leafletMap, {
        zoomControl: true,
        scrollWheelZoom: false,
      }).setView([36.5, -120.5], 6);

      const tileLayer = window.L.tileLayer(
        "https://{s}.basemaps.cartocdn.com/light_all/{z}/{x}/{y}{r}.png",
        {
          attribution: "&copy; OpenStreetMap &copy; CARTO",
          maxZoom: 18,
        }
      );
      tileLayer.on("tileerror", () => {
        state.tileErrorCount += 1;
        if (state.tileErrorCount >= 3) {
          renderOfflineVectorMap(
            state.venues,
            "Interactive Vector Map (Map tiles unavailable offline)"
          );
        }
      });
      tileLayer.addTo(state.leafletMap);
    }

    for (const marker of state.leafletMarkers.values()) {
      marker.remove();
    }
    state.leafletMarkers.clear();

    const accent =
      getComputedStyle(document.documentElement).getPropertyValue("--brand-accent").trim() ||
      "#b45309";
    const primary =
      getComputedStyle(document.documentElement).getPropertyValue("--brand-primary").trim() ||
      "#1c1917";

    const bounds = [];
    for (const venue of venues) {
      if (typeof venue.lat !== "number" || typeof venue.lng !== "number") continue;
      const latlng = [venue.lat, venue.lng];
      bounds.push(latlng);

      const marker = window.L.circleMarker(latlng, {
        radius: 8,
        color: primary,
        weight: 2,
        fillColor: accent,
        fillOpacity: 0.92,
      }).addTo(state.leafletMap);

      // Pure DOM popup (zero raw HTML strings)
      const popupDom = createNode("div");
      popupDom.appendChild(createNode("strong", "", venue.name));
      popupDom.appendChild(
        createNode("div", "", venue.city + " · " + venue.price_tier + " · ★ " + venue.rating)
      );
      const openBtn = createNode("button", "secondary-btn", "Open Details");
      openBtn.type = "button";
      openBtn.style.marginTop = "6px";
      openBtn.addEventListener("click", () => openVenueDrawer(venue.venue_id));
      popupDom.appendChild(openBtn);

      marker.bindPopup(popupDom);
      marker.bindTooltip(venue.name + " (" + venue.price_tier + ")", { direction: "top" });
      marker.on("mouseover", () => highlightVenue(venue.venue_id, true));
      marker.on("mouseout", () => highlightVenue(venue.venue_id, false));

      state.leafletMarkers.set(venue.venue_id, marker);
    }

    if (bounds.length === 1) {
      state.leafletMap.setView(bounds[0], 12);
    } else if (bounds.length > 1) {
      state.leafletMap.fitBounds(bounds, { padding: [32, 32], maxZoom: 12 });
    }
    el.mapBanner.classList.add("hidden");
  }

  // -------------------------------------------------------------------------
  // Slide-Over Details, Menu, Allergen Matrix & Private Dining Drawer
  // -------------------------------------------------------------------------

  function allergenLabel(status) {
    if (status === "safe") return "Safe";
    if (status === "contains") return "Contains";
    if (status === "trace_risk") return "Trace Risk";
    return "Ask Kitchen (Unknown)";
  }

  async function openVenueDrawer(venueId) {
    el.drawerBackdrop.classList.remove("hidden");
    el.detailDrawer.classList.remove("hidden");
    el.drawerEyebrow.textContent = "Loading Venue Profile…";
    el.drawerTitle.textContent = "";
    clearNode(el.drawerContent);
    el.drawerContent.appendChild(createNode("p", "", "Fetching curated details, menu, and allergen matrix…"));

    try {
      const resp = await fetch("/api/v1/venues/" + encodeURIComponent(venueId), {
        headers: buildHeaders(),
      });
      if (!resp.ok) {
        throw new Error("Venue details unavailable (" + resp.status + ")");
      }
      const data = await resp.json();
      const v = data.venue;
      state.activeDrawerVenue = {
        venue_id: v.id,
        name: v.name,
        city: v.city,
        price_tier: v.price_tier,
        booking_policy: v.booking_policy,
      };

      el.drawerEyebrow.textContent = [v.neighborhood, v.city, v.price_tier, "★ " + v.rating]
        .filter(Boolean)
        .join(" · ");
      el.drawerTitle.textContent = v.name;
      clearNode(el.drawerContent);

      // Overview Section
      const overview = createNode("div", "drawer-box");
      overview.appendChild(createNode("p", "", v.narrative_text || v.description));
      overview.appendChild(createNode("p", "", "Hours: " + (v.hours || "See venue")));
      if (v.booking_policy) {
        overview.appendChild(createNode("p", "", "Booking Policy: " + v.booking_policy));
      }
      el.drawerContent.appendChild(overview);

      // Curated Review Section
      if (data.review) {
        const revSec = createNode("div");
        revSec.appendChild(createNode("h3", "drawer-section-title", "Critic & Diner Insights"));
        const revBox = createNode("div", "drawer-box");
        revBox.appendChild(createNode("p", "", data.review.critic_summary));
        if (data.review.atmosphere_notes) {
          revBox.appendChild(createNode("p", "", "Atmosphere: " + data.review.atmosphere_notes));
        }
        if (data.review.augmented_insights) {
          revBox.appendChild(createNode("p", "", "Insider Tip: " + data.review.augmented_insights));
        }
        revSec.appendChild(revBox);
        el.drawerContent.appendChild(revSec);
      }

      // Menu & Color-Coded Allergen Matrix
      if (Array.isArray(data.menu_items) && data.menu_items.length > 0) {
        const menuSec = createNode("div");
        menuSec.appendChild(
          createNode("h3", "drawer-section-title", "Menu & Deterministic Allergen Matrix")
        );
        for (const item of data.menu_items) {
          const row = createNode("div", "menu-item-row");
          const head = createNode("div", "menu-item-head");
          head.appendChild(createNode("span", "", item.name));
          head.appendChild(
            createNode("span", "", item.price_usd ? "$" + Number(item.price_usd).toFixed(0) : "")
          );
          row.appendChild(head);
          if (item.description) {
            row.appendChild(createNode("p", "menu-item-desc", item.description));
          }
          const aGrid = createNode("div", "allergen-grid");
          const allergens = item.allergens || {};
          for (const key of Object.keys(allergens)) {
            const st = allergens[key] || "unknown";
            const badge = createNode(
              "span",
              "allergen-badge allergen-" + st,
              key.toUpperCase() + ": " + allergenLabel(st)
            );
            aGrid.appendChild(badge);
          }
          row.appendChild(aGrid);
          menuSec.appendChild(row);
        }
        if (data.allergen_disclaimer) {
          menuSec.appendChild(createNode("div", "disclaimer-box", data.allergen_disclaimer));
        }
        el.drawerContent.appendChild(menuSec);
      }

      // Private Dining Rooms
      if (Array.isArray(data.private_dining_rooms) && data.private_dining_rooms.length > 0) {
        const pdrSec = createNode("div");
        pdrSec.appendChild(createNode("h3", "drawer-section-title", "Private Dining Rooms"));
        for (const room of data.private_dining_rooms) {
          const box = createNode("div", "drawer-box");
          box.style.marginBottom = "8px";
          box.appendChild(
            createNode(
              "strong",
              "",
              room.name +
                " (" +
                room.min_guests +
                "–" +
                room.max_guests +
                " guests · $" +
                Number(room.min_spend_usd || 0).toLocaleString() +
                " min spend)"
            )
          );
          box.appendChild(createNode("p", "", room.description));
          box.appendChild(createNode("p", "", "Rules: " + room.rules));
          pdrSec.appendChild(box);
        }
        el.drawerContent.appendChild(pdrSec);
      }
    } catch (err) {
      clearNode(el.drawerContent);
      el.drawerContent.appendChild(createNode("p", "elic-error", err.message));
    }
  }

  function closeVenueDrawer() {
    el.drawerBackdrop.classList.add("hidden");
    el.detailDrawer.classList.add("hidden");
  }

  // -------------------------------------------------------------------------
  // 2-Phase HITL Reservation Modal (Draft -> Signed Confirm)
  // -------------------------------------------------------------------------

  function openBookingModal(venue) {
    closeVenueDrawer();
    el.modalBackdrop.classList.remove("hidden");
    el.bookingModal.classList.remove("hidden");
    el.modalTitle.textContent = "Reserve at " + venue.name;
    clearNode(el.modalBody);

    const form = createNode("form");
    form.style.display = "flex";
    form.style.flexDirection = "column";
    form.style.gap = "10px";

    const row1 = createNode("div", "elic-fields");
    const partyGrp = createNode("div", "field-group");
    partyGrp.appendChild(createNode("label", "field-label", "Party Size"));
    const partyInput = createNode("input", "field-input");
    partyInput.type = "number";
    partyInput.min = "1";
    partyInput.max = "50";
    partyInput.value = "2";
    partyGrp.appendChild(partyInput);

    const dtGrp = createNode("div", "field-group");
    dtGrp.appendChild(createNode("label", "field-label", "Date & Time"));
    const dtInput = createNode("input", "field-input");
    dtInput.type = "text";
    dtInput.maxLength = 120;
    dtInput.value = "Friday 7:00 PM";
    dtGrp.appendChild(dtInput);

    row1.appendChild(partyGrp);
    row1.appendChild(dtGrp);

    const row2 = createNode("div", "elic-fields");
    const guestGrp = createNode("div", "field-group");
    guestGrp.appendChild(createNode("label", "field-label", "Guest Name"));
    const guestInput = createNode("input", "field-input");
    guestInput.type = "text";
    guestInput.maxLength = 120;
    guestInput.placeholder = "Your name";
    guestGrp.appendChild(guestInput);

    const dietGrp = createNode("div", "field-group");
    dietGrp.appendChild(createNode("label", "field-label", "Dietary / Allergen Notes"));
    const dietInput = createNode("input", "field-input");
    dietInput.type = "text";
    dietInput.maxLength = 500;
    dietInput.placeholder = "Optional allergy alerts";
    dietGrp.appendChild(dietInput);

    row2.appendChild(guestGrp);
    row2.appendChild(dietGrp);

    const errBox = createNode("div", "elic-error hidden");
    const submitBtn = createNode("button", "primary-btn full-width", "Create 10-Min Table Hold");
    submitBtn.type = "submit";

    form.appendChild(row1);
    form.appendChild(row2);
    form.appendChild(errBox);
    form.appendChild(submitBtn);

    form.addEventListener("submit", async (evt) => {
      evt.preventDefault();
      submitBtn.disabled = true;
      submitBtn.textContent = "Creating Draft Hold…";
      errBox.classList.add("hidden");
      try {
        const resp = await fetch("/api/v1/reservations/draft", {
          method: "POST",
          headers: buildHeaders({ "Content-Type": "application/json" }),
          body: JSON.stringify({
            venue_id: venue.venue_id,
            party_size: Number(partyInput.value || 2),
            requested_at: dtInput.value.trim() || "Friday 7:00 PM",
            guest_name: guestInput.value.trim(),
            dietary_notes: dietInput.value.trim(),
          }),
        });
        const data = await resp.json();
        if (!resp.ok) {
          const msg =
            data.detail && typeof data.detail === "object"
              ? data.detail.message
              : data.detail || "Unable to create hold.";
          throw new Error(msg);
        }
        clearNode(el.modalBody);
        el.modalBody.appendChild(buildElicitationCard(data));
      } catch (err) {
        submitBtn.disabled = false;
        submitBtn.textContent = "Create 10-Min Table Hold";
        errBox.textContent = err.message;
        errBox.classList.remove("hidden");
      }
    });

    el.modalBody.appendChild(form);
  }

  function closeBookingModal() {
    el.modalBackdrop.classList.add("hidden");
    el.bookingModal.classList.add("hidden");
  }

  // -------------------------------------------------------------------------
  // Event Bindings & Bootstrap
  // -------------------------------------------------------------------------

  function bindEvents() {
    el.tenantSwitcher.addEventListener("change", async () => {
      const nextSlug = el.tenantSwitcher.value;
      state.tenantSlug = nextSlug;
      state.selectedPrices.clear();
      state.selectedDietary.clear();
      state.selectedRegion = "";
      for (const chip of document.querySelectorAll(".filter-chip.active")) {
        chip.classList.remove("active");
      }
      const nextPath =
        nextSlug === "public-discovery" ? "/" : "/b/" + encodeURIComponent(nextSlug);
      if (window.history && window.history.pushState) {
        window.history.pushState({}, "", nextPath);
      }
      await loadConfigAndInit();
    });

    el.priceChips.addEventListener("click", (evt) => {
      const btn = evt.target.closest(".filter-chip");
      if (!btn || !btn.dataset.price) return;
      const tier = btn.dataset.price;
      if (state.selectedPrices.has(tier)) {
        state.selectedPrices.delete(tier);
        btn.classList.remove("active");
      } else {
        state.selectedPrices.add(tier);
        btn.classList.add("active");
      }
      fetchFilteredVenues();
    });

    el.dietaryChips.addEventListener("click", (evt) => {
      const btn = evt.target.closest(".filter-chip");
      if (!btn || !btn.dataset.dietary) return;
      const tag = btn.dataset.dietary;
      if (state.selectedDietary.has(tag)) {
        state.selectedDietary.delete(tag);
        btn.classList.remove("active");
      } else {
        state.selectedDietary.add(tag);
        btn.classList.add("active");
      }
      fetchFilteredVenues();
    });

    el.regionSelect.addEventListener("change", () => {
      state.selectedRegion = el.regionSelect.value;
      fetchFilteredVenues();
    });

    el.sortSelect.addEventListener("change", () => {
      state.sortBy = el.sortSelect.value;
      fetchFilteredVenues();
    });

    el.resetFiltersBtn.addEventListener("click", () => {
      state.selectedPrices.clear();
      state.selectedDietary.clear();
      state.selectedRegion = "";
      el.regionSelect.value = "";
      for (const chip of document.querySelectorAll(".filter-chip.active")) {
        chip.classList.remove("active");
      }
      fetchFilteredVenues();
    });

    for (const segBtn of document.querySelectorAll(".seg-btn")) {
      segBtn.addEventListener("click", () => {
        const mode = segBtn.dataset.view;
        state.viewMode = mode;
        for (const b of document.querySelectorAll(".seg-btn")) {
          b.classList.toggle("active", b === segBtn);
        }
        el.exploreBody.className = "explore-body view-" + mode;
        if (state.leafletMap && mode !== "cards") {
          setTimeout(() => state.leafletMap.invalidateSize(), 120);
        }
      });
    }

    // Mobile pane toggle
    el.paneChat.classList.add("mobile-active");
    for (const tab of document.querySelectorAll(".mobile-tab")) {
      tab.addEventListener("click", () => {
        const target = tab.dataset.mobilePane;
        for (const t of document.querySelectorAll(".mobile-tab")) {
          t.classList.toggle("active", t === tab);
        }
        el.paneChat.classList.toggle("mobile-active", target === "chat");
        el.paneExplore.classList.toggle("mobile-active", target === "explore");
        if (target === "explore" && state.leafletMap) {
          setTimeout(() => state.leafletMap.invalidateSize(), 120);
        }
      });
    }

    el.chatForm.addEventListener("submit", (evt) => {
      evt.preventDefault();
      sendChatMessage(el.chatInput.value);
    });

    el.newChatBtn.addEventListener("click", resetConversation);
    el.closeDrawerBtn.addEventListener("click", closeVenueDrawer);
    el.drawerBackdrop.addEventListener("click", closeVenueDrawer);
    el.drawerReserveBtn.addEventListener("click", () => {
      if (state.activeDrawerVenue) {
        openBookingModal(state.activeDrawerVenue);
      }
    });

    el.closeModalBtn.addEventListener("click", closeBookingModal);
    el.modalBackdrop.addEventListener("click", closeBookingModal);

    document.addEventListener("keydown", (evt) => {
      if (evt.key === "Escape") {
        closeVenueDrawer();
        closeBookingModal();
      }
    });
  }

  async function bootstrap() {
    state.tenantSlug = parseInitialSlug();
    bindEvents();
    await Promise.all([loadHealth(), loadConfigAndInit()]);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bootstrap);
  } else {
    bootstrap();
  }
})();
