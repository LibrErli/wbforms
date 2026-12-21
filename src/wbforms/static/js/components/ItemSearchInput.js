import { apiFetch } from "../api.js";
import { getConfig } from "../config.js";
import { useI18n } from "../i18n.js";
import { getLabel } from "../labelCache.js";

export default {
  name: "ItemSearchInput",
  props: {
    modelValue: { type: String, default: "" },
    label: { type: String, default: "" },
    searchText: { type: String, default: "" },
    withSearchAction: { type: Boolean, default: false },
    // null = not set by the parent: fall back to the deployment-wide config
    // flag (WBFORMS_ENTITY_SEARCH_AUTOCOMPLETE via /api/config).
    autocomplete: { type: Boolean, default: null },
  },
  emits: ["update:modelValue", "update:label", "update:searchText", "search"],
  setup(props, { emit }) {
    const { ref, computed, watch, nextTick, onMounted, onBeforeUnmount } = Vue;
    const { t } = useI18n();

    // --- Selected state ---
    const selectedQid = ref("");
    const selectedLabel = ref(props.label || "");

    // Link to the item on Wikidata (not the local Wikibase/FactGrid instance)
    const itemUrl = computed(
      () => `https://database.factgrid.de/entity/${selectedQid.value}`,
    );

    // --- Search state ---
    const isSearching = ref(true);
    const searchText = ref(props.searchText || "");
    const suggestions = ref([]);
    const activeIdx = ref(-1);
    const searchError = ref("");
    let debounceTimer = null;

    // Autocomplete dropdown fed by /api/entity-search (target Wikibase).
    // Resolution order: the `autocomplete` prop wins when the parent sets it;
    // otherwise the deployment-wide flag WBFORMS_ENTITY_SEARCH_AUTOCOMPLETE
    // (served through /api/config) applies. The downstream search result lists
    // emitted via the "search" event are independent of this flag. Defaults to
    // true so the dropdown keeps working when the config cannot be loaded.
    const configAutocomplete = ref(true);
    const autocompleteEnabled = computed(() =>
      props.autocomplete !== null ? props.autocomplete : configAutocomplete.value,
    );

    // Root element, used to detect clicks outside the autocomplete
    const wrapEl = ref(null);

    function onDocumentClick(e) {
      if (wrapEl.value && !wrapEl.value.contains(e.target)) {
        suggestions.value = [];
      }
    }
    onMounted(() => {
      document.addEventListener("click", onDocumentClick);
      getConfig()
        .then((cfg) => {
          configAutocomplete.value = cfg?.entity_search_autocomplete !== false;
        })
        .catch(() => {
          /* keep the default when the config cannot be loaded */
        });
    });
    onBeforeUnmount(() => document.removeEventListener("click", onDocumentClick));

    // --- Initialise from prop ---
    async function initFromQid(qid) {
      console.log(`ItemSearchInput.initFromQid - starting for qid:`, qid);
      selectedQid.value = qid;
      selectedLabel.value = "";
      isSearching.value = false;
      emit("update:label", "");
      console.log(`ItemSearchInput.initFromQid - set isSearching=false, selectedQid=`, selectedQid.value);
      const label = await getLabel(qid);
      console.log(`ItemSearchInput.initFromQid - got label for ${qid}:`, label);
      if (selectedQid.value === qid) {
        selectedLabel.value = label;
        emit("update:label", label || qid);
        console.log(`ItemSearchInput.initFromQid - set selectedLabel=`, selectedLabel.value);
      } else {
        console.log(`ItemSearchInput.initFromQid - WARNING: selectedQid changed, not setting label`);
      }
    }

    // Initialise (and re-initialise) the chip/label from the current value via an immediate watch.
    // Doing this as an effect — rather than a one-time read at creation — makes the displayed value
    // and resolved label independent of mount timing: when the inline editor mounts with its
    // model-value already set, the chip + label populate on the first open.
    watch(
      () => props.modelValue,
      (v) => {
        console.log(`ItemSearchInput watch - modelValue changed to:`, v, `current selectedQid:`, selectedQid.value);
        if (v === selectedQid.value) return;
        if (v && /^Q\d+$/i.test(v)) {
          console.log(`ItemSearchInput - calling initFromQid with:`, v);
          initFromQid(v);
        } else {
          console.log(`ItemSearchInput - clearing selection`);
          selectedQid.value = "";
          selectedLabel.value = "";
          isSearching.value = true;
          searchText.value = "";
          suggestions.value = [];
        }
      },
      { immediate: true },
    );

    // Sync the input when the parent sets searchText programmatically (e.g.
    // the Besucherbuch result card re-uses a label as a new search term).
    // No-op for changes originating from this component's own input, since
    // the internal ref already holds the same value then.
    watch(
      () => props.searchText,
      (v) => {
        if ((v ?? "") !== searchText.value) searchText.value = v ?? "";
      },
    );

    // --- Mode transitions ---
    function enterSearch() {
      searchText.value = selectedLabel.value || selectedQid.value;
      suggestions.value = [];
      searchError.value = "";
      isSearching.value = true;
      emit("update:searchText", searchText.value);
      // Auto-trigger search so suggestions appear immediately with the pre-filled text
      nextTick(() => {
        if (searchText.value.trim()) onSearchInput();
      });
    }

    function cancelSearch() {
      if (selectedQid.value) {
        isSearching.value = false;
        emit("update:searchText", "");
      } else {
        searchText.value = "";
        suggestions.value = [];
        emit("update:searchText", "");
      }
    }

    function clearSelection() {
      selectedQid.value = "";
      selectedLabel.value = "";
      isSearching.value = true;
      searchText.value = "";
      suggestions.value = [];
      emit("update:modelValue", "");
      emit("update:label", "");
      emit("update:searchText", "");
    }

    function select(item) {
      selectedQid.value = item.id;
      selectedLabel.value = item.label || "";
      suggestions.value = [];
      isSearching.value = false;
      emit("update:modelValue", item.id);
      emit("update:label", item.label || item.id);
      emit("update:searchText", "");
    }

    async function confirmQid(qid) {
      selectedQid.value = qid;
      selectedLabel.value = "";
      isSearching.value = false;
      suggestions.value = [];
      emit("update:modelValue", qid);
      emit("update:label", "");
      emit("update:searchText", "");
      const label = await getLabel(qid);
      if (selectedQid.value === qid) {
        selectedLabel.value = label;
        emit("update:label", label || qid);
      }
    }

    // --- Search input handlers ---
    async function onSearchInput() {
      activeIdx.value = -1;
      clearTimeout(debounceTimer);
      searchError.value = "";
      const q = searchText.value.trim();
      emit("update:searchText", q);
      if (!q || !autocompleteEnabled.value) {
        suggestions.value = [];
        return;
      }
      debounceTimer = setTimeout(async () => {
        try {
          const data = await apiFetch(
            `/api/entity-search?q=${encodeURIComponent(q)}&limit=80`,
          );
          suggestions.value = data?.results || [];
          searchError.value = "";
        } catch (e) {
          suggestions.value = [];
          searchError.value = e.message || t("search_failed");
        }
      }, 300);
    }

    // Trigger the search explicitly (Enter): refresh suggestions and notify
    // the parent to run its searches.
    function triggerSearch() {
      clearTimeout(debounceTimer);
      onSearchInput();
      emit("search", searchText.value.trim());
    }

    // Search-icon click: run the search and close the autocomplete
    // (no suggestion refetch, so it stays closed).
    function onSearchIconClick() {
      clearTimeout(debounceTimer);
      suggestions.value = [];
      activeIdx.value = -1;
      const q = searchText.value.trim();
      emit("update:searchText", q);
      emit("search", q);
    }

    function onBlur() {
      setTimeout(() => {
        const q = searchText.value.trim();
        if (q.match(/^Q\d+$/i)) {
          confirmQid(q);
        } else if (selectedQid.value) {
          isSearching.value = false;
        }
        suggestions.value = [];
      }, 150);
    }

    function onKey(e) {
      if (e.key === "Enter") {
        if (activeIdx.value >= 0 && suggestions.value[activeIdx.value]) {
          select(suggestions.value[activeIdx.value]);
        } else {
          const q = searchText.value.trim();
          if (q.match(/^Q\d+$/i)) {
            confirmQid(q);
          }
          triggerSearch();
        }
        e.preventDefault();
        return;
      }
      if (!suggestions.value.length) return;
      if (e.key === "ArrowDown") {
        activeIdx.value = Math.min(
          activeIdx.value + 1,
          suggestions.value.length - 1,
        );
        e.preventDefault();
      } else if (e.key === "ArrowUp") {
        activeIdx.value = Math.max(activeIdx.value - 1, 0);
        e.preventDefault();
      } else if (e.key === "Escape") {
        suggestions.value = [];
        if (selectedQid.value) isSearching.value = false;
      }
    }

    return {
      wrapEl,
      selectedQid,
      selectedLabel,
      itemUrl,
      isSearching,
      searchText,
      suggestions,
      activeIdx,
      searchError,
      enterSearch,
      cancelSearch,
      clearSelection,
      select,
      onSearchInput,
      triggerSearch,
      onSearchIconClick,
      onBlur,
      onKey,
      t,
    };
  },
  template: `
    <div class="search-wrap" ref="wrapEl">
      <!-- Selected mode: chip -->
      <div v-if="!isSearching && selectedQid" class="item-chip">
        <a
          class="item-chip-link"
          :href="itemUrl"
          target="_blank"
          rel="noopener noreferrer"
          :title="t('search_open_item')"
        >
          <span class="item-chip-label">{{ selectedLabel || selectedQid }}</span>
          <span class="item-chip-id">({{ selectedQid }})</span>
          <icon name="external" :size="13" />
        </a>
        <div class="item-chip-actions">
          <button class="icon-btn" type="button" @click="enterSearch" :title="t('search_change')">
            <icon name="pencil" />
          </button>
          <button class="icon-btn danger" type="button" @click="clearSelection" :title="t('search_clear')">
            <icon name="trash" />
          </button>
        </div>
      </div>

      <!-- Search mode -->
      <template v-else>
        <div class="search-row">
          <div class="search-input-wrap" :class="{ 'has-search-trigger': withSearchAction }">
            <input
              v-model="searchText"
              type="text"
              :placeholder="t('search_placeholder')"
              @input="onSearchInput"
              @blur="onBlur"
              @keydown="onKey"
              autocomplete="off"
            />
            <button v-if="withSearchAction" class="icon-btn search-trigger" type="button"
                    @mousedown.prevent
                    @click="onSearchIconClick" :title="t('entity_search_external')">
              <icon name="search" :size="14" />
            </button>
          </div>
          <button v-if="selectedQid" class="icon-btn" type="button"
                  @click="cancelSearch" :title="t('search_cancel')">
            <icon name="x" />
          </button>
        </div>
        <div v-if="suggestions.length" class="suggestions">
          <div
            v-for="(s, i) in suggestions"
            :key="s.id"
            class="suggestion-item"
            :class="{ active: i === activeIdx }"
            @mousedown.prevent="select(s)"
          >
            <span class="suggestion-label">{{ s.label }}</span>
            <span class="suggestion-id">({{ s.id }})</span>
            <br><span class="suggestion-desc">{{ s.description }}</span>
          </div>
        </div>
        <small v-if="searchError" style="color:var(--del-color)">{{ searchError }}</small>
      </template>
    </div>
  `,
};
