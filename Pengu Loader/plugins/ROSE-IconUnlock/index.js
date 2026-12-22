/**
 * @name Rose-IconUnlock
 * @author Rose Team
 * @description Preview and pick any summoner icon, owned or not. Local only:
 * nothing is sent to Riot's servers, so only you ever see the change, in
 * your own client (the summoner icon others see of you is unaffected).
 */
(() => {
  const LOG_PREFIX = "[Rose-IconUnlock]";
  const STYLE_ID = "rose.icon-unlock-style";
  const MODAL_ID = "rose.icon-unlock-modal";
  const DATASTORE_KEY = "rose.icon-unlock.selected-icon";
  const ICON_LIST_URL =
    "https://raw.communitydragon.org/latest/plugins/rcp-be-lol-game-data/global/default/v1/summoner-icons.json";
  const ITEMS_PER_PAGE = 32;

  const log = {
    info: (msg) => console.info(`${LOG_PREFIX} ${msg}`),
    warn: (msg, extra) => console.warn(`${LOG_PREFIX} ${msg}`, extra ?? ""),
    error: (msg, extra) => console.error(`${LOG_PREFIX} ${msg}`, extra ?? ""),
  };

  // Freezes an element's own backgroundImage/content against the client's
  // own code writing over it a moment later (observed on the hovercard and
  // parties regalia elements, which re-apply their real icon on a timer).
  function freezeStyleProperty(style, property) {
    let value = style[property];
    try {
      Object.defineProperty(style, property, {
        configurable: false,
        get: () => value,
        set: (v) => v,
      });
    } catch {
      // Already frozen by an earlier call, or the engine refused: harmless.
    }
  }

  class IconUnlock {
    constructor() {
      this.summonerId = null;
      this.puuid = null;
      this.currentIconId = null;
      this.iconsData = null;
      this.dataLoaded = false;
      this.button = null;
      this.buttonWatcher = null;
      this.applyTimeouts = [];
      this.applyInterval = null;
      this.domObserver = null;
      this.searchQuery = "";
      this.page = 1;
      this.init();
    }

    async init() {
      try {
        const res = await fetch("/lol-summoner/v1/current-summoner");
        const data = await res.json();
        this.summonerId = data.summonerId;
        this.puuid = data.puuid;
      } catch (e) {
        log.warn("could not read current summoner (icon override still applies, just less reliably)", e);
      }

      this.applySavedIcon();
      this.watchForEditorButton();
    }

    async loadIconsData() {
      if (this.dataLoaded) return;
      try {
        const response = await fetch(ICON_LIST_URL);
        const icons = await response.json();
        this.iconsData = icons.filter((icon) => icon.id !== -1);
      } catch (e) {
        log.error("could not load the summoner icon list", e);
        this.iconsData = [];
      }
      this.dataLoaded = true;
    }

    // The gear button lives next to the client's own icon editor, which only
    // exists in the profile/collection screen that lets you edit your icon.
    watchForEditorButton() {
      const isEditorVisible = () => {
        const header = document.querySelector(".identity-customizer-icon-header");
        return !!header && header.offsetParent !== null;
      };

      const sync = () => {
        if (isEditorVisible()) {
          if (!this.button) {
            this.button = this.createButton();
            this.button.addEventListener("click", () => this.openModal());
          }
        } else if (this.button) {
          this.button.remove();
          this.button = null;
        }
      };

      sync();
      this.buttonWatcher = setInterval(sync, 250);
    }

    createButton() {
      const button = document.createElement("button");
      const img = document.createElement("img");
      img.src = "/fe/lol-uikit/images/icon_settings.png";
      img.style.width = "15px";
      img.style.height = "15px";
      img.style.display = "block";
      button.appendChild(img);
      Object.assign(button.style, {
        position: "fixed",
        bottom: "515px",
        right: "350px",
        zIndex: "9999",
        padding: "5px",
        width: "20px",
        height: "20px",
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        backgroundColor: "#1e292c",
        border: "2px solid #c8aa6e",
        borderRadius: "50%",
        cursor: "pointer",
        boxShadow: "0 2px 10px rgba(0,0,0,0.3)",
      });
      button.title = "Rose: pick any summoner icon (local preview only)";
      document.body.appendChild(button);
      return button;
    }

    // Applies the saved pick to every place the client renders our own
    // summoner icon that we know of, and keeps re-applying it for a while:
    // several of these elements redraw their real icon on their own timer
    // shortly after they appear, which would otherwise undo the swap.
    async applySavedIcon() {
      this.stopApplying();
      const selectedId = await window.DataStore.get(DATASTORE_KEY);
      if (!selectedId) return;

      this.currentIconId = selectedId;
      const iconUrl = `/lol-game-data/assets/v1/profile-icons/${selectedId}.jpg`;

      const style = document.createElement("style");
      style.id = STYLE_ID;
      style.textContent = `
        :root { --rose-icon-override: url("${iconUrl}"); }
        .lol-regalia-summoner-icon {
          background-image: var(--rose-icon-override) !important;
        }
      `;
      document.head.appendChild(style);

      const swap = (element) => {
        if (element.classList && element.classList.contains("lol-regalia-summoner-icon")) {
          element.style.backgroundImage = "var(--rose-icon-override)";
          freezeStyleProperty(element.style, "backgroundImage");
        }
        const crestIcon = element.shadowRoot
          ?.querySelector("lol-regalia-crest-v2-element")
          ?.shadowRoot?.querySelector(".lol-regalia-summoner-icon");
        if (crestIcon) {
          crestIcon.style.backgroundImage = "var(--rose-icon-override)";
          freezeStyleProperty(crestIcon.style, "backgroundImage");
        }
      };

      const selectors = [
        ".lol-regalia-summoner-icon",
        `lol-regalia-hovercard-v2-element[summoner-id="${this.summonerId}"]`,
        `lol-regalia-profile-v2-element[summoner-id="${this.summonerId}"]`,
        `lol-regalia-parties-v2-element[summoner-id="${this.summonerId}"]`,
        `lol-regalia-crest-v2-element[voice-puuid="${this.puuid}"]`,
      ];
      const combinedSelector = selectors.join(", ");

      const applyEverywhere = () => {
        if (this.currentIconId !== selectedId) return; // superseded by a newer pick
        document.querySelectorAll(combinedSelector).forEach(swap);
      };

      applyEverywhere();
      this.applyTimeouts = [200, 500, 1000, 2000].map((delay) => setTimeout(applyEverywhere, delay));
      this.applyInterval = setInterval(applyEverywhere, 2000);

      this.domObserver = new MutationObserver((mutations) => {
        for (const mutation of mutations) {
          for (const node of mutation.addedNodes) {
            if (!(node instanceof Element)) continue;
            if (node.matches(combinedSelector)) swap(node);
            node.querySelectorAll?.(combinedSelector).forEach(swap);
          }
        }
      });
      this.domObserver.observe(document.body, { childList: true, subtree: true });
    }

    stopApplying() {
      this.domObserver?.disconnect();
      this.domObserver = null;
      if (this.applyInterval) clearInterval(this.applyInterval);
      this.applyInterval = null;
      this.applyTimeouts.forEach(clearTimeout);
      this.applyTimeouts = [];
      document.getElementById(STYLE_ID)?.remove();
      this.currentIconId = null;
    }

    getFilteredIcons() {
      if (!this.dataLoaded || !this.iconsData) return [];
      const sorted = [...this.iconsData].sort((a, b) => b.id - a.id);
      if (!this.searchQuery) return sorted;
      return sorted.filter((icon) => icon.title?.toLowerCase().includes(this.searchQuery));
    }

    async openModal() {
      document.getElementById(MODAL_ID)?.remove();
      this.searchQuery = "";
      this.page = 1;

      const modal = document.createElement("div");
      modal.id = MODAL_ID;
      Object.assign(modal.style, {
        position: "fixed", inset: "0", backgroundColor: "rgba(0,0,0,0.8)",
        zIndex: "10000", display: "flex", alignItems: "center", justifyContent: "center",
      });

      const content = document.createElement("div");
      Object.assign(content.style, {
        backgroundColor: "#131312", padding: "10px", borderRadius: "15px",
        maxWidth: "1200px", width: "80%", maxHeight: "600px", height: "100%",
        overflow: "hidden", boxShadow: "0 0 30px rgba(0,0,0,0.7)", position: "relative",
        boxSizing: "border-box", display: "flex", flexDirection: "column",
      });

      const reminder = document.createElement("div");
      Object.assign(reminder.style, {
        color: "#c8aa6e", fontSize: "11px", fontWeight: "bold", textAlign: "right",
        padding: "10px", marginRight: "30px",
      });
      reminder.textContent = "ONLY YOU SEE THIS - OTHERS STILL SEE YOUR REAL ICON";
      content.appendChild(reminder);

      const searchInput = document.createElement("input");
      searchInput.type = "text";
      searchInput.placeholder = "Search...";
      Object.assign(searchInput.style, {
        position: "absolute", top: "15px", left: "15px", zIndex: "10001",
        backgroundColor: "#1e292c", color: "#f0e6d2", border: "1px solid #3c3c41",
        borderRadius: "4px", padding: "4px 8px",
      });
      content.appendChild(searchInput);

      const closeBtn = document.createElement("button");
      closeBtn.textContent = "×";
      Object.assign(closeBtn.style, {
        position: "absolute", top: "10px", right: "15px", width: "20px", height: "20px",
        backgroundColor: "#c8aa6e", color: "#131312", borderRadius: "50%", border: "none",
        cursor: "pointer", lineHeight: "20px", textAlign: "center",
      });
      const closeModal = () => modal.remove();
      closeBtn.addEventListener("click", closeModal);
      content.appendChild(closeBtn);

      const listContainer = document.createElement("div");
      Object.assign(listContainer.style, { flex: "1", overflow: "hidden", marginTop: "25px", padding: "10px", boxSizing: "border-box" });
      const list = document.createElement("div");
      Object.assign(list.style, {
        display: "grid", gridTemplateColumns: "repeat(auto-fill, minmax(100px, 1fr))",
        gap: "15px", width: "100%", boxSizing: "border-box",
      });
      listContainer.appendChild(list);
      content.appendChild(listContainer);

      const pagination = document.createElement("div");
      Object.assign(pagination.style, { display: "flex", justifyContent: "flex-end", alignItems: "center", gap: "15px", padding: "8px" });
      const prevButton = document.createElement("button");
      prevButton.textContent = "<";
      const nextButton = document.createElement("button");
      nextButton.textContent = ">";
      const pageInfo = document.createElement("span");
      pageInfo.style.color = "#c8aa6e";
      [prevButton, nextButton].forEach((b) => Object.assign(b.style, {
        backgroundColor: "#1e292c", color: "#c8aa6e", border: "1px solid #3c3c41",
        borderRadius: "4px", cursor: "pointer", padding: "4px 10px",
      }));
      pagination.append(prevButton, pageInfo, nextButton);
      content.appendChild(pagination);

      modal.appendChild(content);
      document.body.appendChild(modal);

      modal.addEventListener("click", (e) => {
        if (e.target === modal) closeModal();
      });
      const onEscape = (e) => {
        if (e.key === "Escape") {
          closeModal();
          document.removeEventListener("keydown", onEscape);
        }
      };
      document.addEventListener("keydown", onEscape);

      if (!this.dataLoaded) {
        list.innerHTML = `<div style="grid-column:1/-1;text-align:center;padding:40px;color:#728581;">Loading icons...</div>`;
        await this.loadIconsData();
      }

      const render = async () => {
        const filtered = this.getFilteredIcons();
        const totalPages = Math.max(1, Math.ceil(filtered.length / ITEMS_PER_PAGE));
        this.page = Math.min(this.page, totalPages);
        pageInfo.textContent = `${this.page}/${totalPages}`;
        prevButton.disabled = this.page <= 1;
        nextButton.disabled = this.page >= totalPages;

        const start = (this.page - 1) * ITEMS_PER_PAGE;
        const pageIcons = filtered.slice(start, start + ITEMS_PER_PAGE);
        await this.renderIconGrid(list, pageIcons);
      };

      searchInput.addEventListener("input", () => {
        this.searchQuery = searchInput.value.toLowerCase().trim();
        this.page = 1;
        render();
      });
      prevButton.addEventListener("click", () => {
        this.page -= 1;
        render();
      });
      nextButton.addEventListener("click", () => {
        this.page += 1;
        render();
      });

      await render();
    }

    async renderIconGrid(list, icons) {
      list.innerHTML = "";
      if (icons.length === 0) {
        list.innerHTML = `<div style="grid-column:1/-1;text-align:center;padding:40px;color:#728581;">No icons found.</div>`;
        return;
      }

      const currentIconId = await window.DataStore.get(DATASTORE_KEY);
      icons.forEach((icon) => {
        const item = document.createElement("div");
        Object.assign(item.style, {
          padding: "10px", backgroundColor: "#21211F", borderRadius: "8px", cursor: "pointer",
          border: icon.id === currentIconId ? "2px solid #c8aa6e" : "2px solid transparent",
          display: "flex", flexDirection: "column", alignItems: "center", gap: "8px", boxSizing: "border-box",
        });

        const img = document.createElement("img");
        img.src = `/lol-game-data/assets/v1/profile-icons/${icon.id}.jpg`;
        Object.assign(img.style, { width: "100%", height: "100%", objectFit: "cover", borderRadius: "4px" });
        img.onerror = () => item.remove();

        item.appendChild(img);
        item.addEventListener("click", async () => {
          await window.DataStore.set(DATASTORE_KEY, icon.id);
          await this.applySavedIcon();
          document.getElementById(MODAL_ID)?.remove();
        });
        list.appendChild(item);
      });
    }
  }

  window.addEventListener("load", () => {
    try {
      window.RoseIconUnlock = new IconUnlock();
      log.info("icon preview overrides active");
    } catch (e) {
      log.error("init failed", e);
    }
  });
})();
