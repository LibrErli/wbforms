import { apiFetch, apiPost } from "../api.js";
import { getConfig } from "../config.js";
import { isHttpUrl } from "../util.js";
import { LANGUAGES, useI18n } from "../i18n.js";
import LocalDataInfoModal from "./LocalDataInfoModal.js";
import LocalDataEditModal from "./LocalDataEditModal.js";
import CommitDialog from "./CommitDialog.js";
import FieldInput from "./FieldInput.js";
import ItemSearchInput from "./ItemSearchInput.js";
import StatementListEditor from "./StatementListEditor.js";

function isEmptyValue(v) {
  return v == null || v === "" || (Array.isArray(v) && v.length === 0);
}

function stringifyForCompare(v) {
  if (v == null) return null;
  return Array.isArray(v) ? v.join("\x01") : String(v);
}

export default {
  name: "EntityEditor",
  components: { FieldInput, StatementListEditor, CommitDialog, ItemSearchInput, LocalDataInfoModal, LocalDataEditModal },
  props: {
    schema: { default: null },
    username: { type: String, default: null },
  },
  emits: ["logout"],
  setup(props, { emit }) {
    const { ref, reactive, computed, watch, onMounted, nextTick } = Vue;
    const { t, locale, setLocale } = useI18n();

    const getEntityLabel = (entity) => {
      // Falls local_names vorhanden: verwende den Wert für die aktuelle Sprache
      if (entity.local_names?.[locale.value]) {
        return entity.local_names[locale.value].local_name_value;
      }
      // Fallback: technischer Name (z. B. für nicht annotierte Klassen)
      return entity.name;
    };

    const selectedEntityName = ref("");
    const qidInput = ref("");
    const qidLabel = ref("");
    const searchText = ref("");
    const loadedData = ref(null);
    const pendingData = reactive({});
    const isNew = ref(false);
    const loadError = ref("");
    const loadLoading = ref(false);
    const success = ref("");
    const sitelinkWarnings = ref([]);
    const commitOpen = ref(false);

    const pendingStatements = reactive({});
    const clearSignal = ref(0);

    // Wikidata external search state
    const wdResults = ref([]);
    const wdSearchLoading = ref(false);
    const wdSearchError = ref("");
    const wdSearchActive = ref(false);
    const wdSearchQuery = ref("");
    const wdContinue = ref(null);
    const wdTotalHits = ref(0);
    const wdLoadingMore = ref(false);
    const wdImportingId = ref(null);
    const wdImportError = ref("");

    // FactGrid (local Wikibase) search state
    const fgResults = ref([]);
    const fgSearchLoading = ref(false);
    const fgSearchError = ref("");
    const fgSearchActive = ref(false);
    const fgSearchQuery = ref("");
    const fgContinue = ref(null);
    const fgTotalHits = ref(0);
    const fgLoadingMore = ref(false);
    const fgLoadingId = ref(null);

    // GND (lobid.org) search state
    const gndResults = ref([]);
    const gndSearchLoading = ref(false);
    const gndSearchError = ref("");
    const gndSearchActive = ref(false);
    const gndSearchQuery = ref("");
    const gndContinue = ref(null);
    const gndTotalHits = ref(0);
    const gndLoadingMore = ref(false);
    const gndImportingId = ref(null);
    const gndImportError = ref("");

    // Local data (XLSX sources) search state. A search always runs across ALL
    // configured sources; results are stored per source id and the card shows
    // one source at a time via the tab strip below the card header.
    const ldSources = ref([]);        // [{id, labels}] from /api/config
    const ldResults = reactive({});   // sourceId -> results array
    const ldTotalHits = reactive({}); // sourceId -> total hits
    const ldSearchLoading = ref(false);
    const ldSearchError = ref("");
    const ldSearchActive = ref(false);
    const ldSearchQuery = ref("");
    const ldLoadingId = ref(null);
    const ldActiveTab = ref("");

    // Client-side filter over the active tab's results, toggled via the
    // search icon in the card header. Works in search mode as well as in the
    // "show all data" mode without another API call.
    const ldFilter = ref("");
    const ldFilterOpen = ref(false);

    // Client-side sorting of the active tab's results: a field <select> plus
    // a direction toggle (⇅) next to it. Empty field = ingest order (unsorted).
    const ldSortField = ref("");
    const ldSortAsc = ref(true);

    // Inline detail view in the search card: id of the result whose full row
    // is expanded below its description line (one entry at a time).
    const ldExpandedId = ref(null);

    // True while the card shows all dump records ("Lokale Daten zeigen"):
    // the card then fills the screen height instead of the
    // (possibly manually resized) search height.
    const ldShowAll = ref(false);

    // Local data info modal: keeps the XLS row of a "Neu"-started entry
    // available while editing (draggable, re-openable from the rail).
    const ldInfoEntry = ref(null);
    const ldInfoOpen = ref(false);
    const ldEditEntry = ref(null);
    const ldEditOpen = ref(false);
    const ldEditSaving = ref(false);
    const ldEditError = ref("");

    // Collapse state of the external search result cards (header stays visible).
    const searchCollapsed = reactive({ fg: false, wd: false, gnd: false, ld: false });

    // Copy-to-clipboard feedback: tracks which value was recently copied so the
    // icon can briefly switch to a check mark.
    const copiedKey = ref("");
    let copiedTimer = null;

    async function copyToClipboard(key, value) {
      try {
        await navigator.clipboard.writeText(value);
      } catch {
        const ta = document.createElement("textarea");
        ta.value = value;
        ta.style.position = "fixed";
        ta.style.opacity = "0";
        document.body.appendChild(ta);
        ta.select();
        document.execCommand("copy");
        ta.remove();
      }
      copiedKey.value = key;
      clearTimeout(copiedTimer);
      copiedTimer = setTimeout(() => {
        copiedKey.value = "";
      }, 1500);
    }

    function parseFormUrl() {
      const parts = window.location.pathname.split("/").filter(Boolean);
      if (parts[0] !== "form") return null;
      return { entitySlug: parts[1] ?? null, action: parts[2] ?? null };
    }

    function pushFormUrl(entitySlug, action = null) {
      const path = action
        ? `/form/${entitySlug}/${action}`
        : `/form/${entitySlug}`;
      history.pushState(null, "", path);
    }

    const entities = computed(() =>
      Array.isArray(props.schema)
        ? props.schema
        : (props.schema?.entities ?? []),
    );
    const selectedEntity = computed(
      () =>
        entities.value.find((e) => e.name === selectedEntityName.value) ?? null,
    );
    
    // Log when entity changes to check for default_value
    watch(selectedEntity, (newVal) => {
      if (newVal) {
        console.log("Selected entity:", newVal.name);
        console.log("Entity fields:", newVal.fields);
        const instanceOfField = newVal.fields?.find(f => f.name === "instance_of");
        if (instanceOfField) {
          console.log("instance_of field:", instanceOfField);
          console.log("instance_of default_value:", instanceOfField.default_value);
          console.log("instance_of annotations:", instanceOfField.annotations);
        }
      }
    });
    const simpleFields = computed(() =>
      (selectedEntity.value?.fields ?? []).filter(
        (f) => f.field_type !== "statement_list",
      ),
    );
    const statementFields = computed(() =>
      (selectedEntity.value?.fields ?? []).filter(
        (f) => f.field_type === "statement_list",
      ),
    );
    const loadedQid = computed(() => loadedData.value?.qid ?? null);

    // Pending-change count for the commit button badge. Best-effort: counts
    // simple-field diffs + source-list diffs + statement ops. Detailed diff
    // still lives in CommitDialog; this is just for the "(N)" indicator.
    const pendingCount = computed(() => {
      if (!selectedEntity.value) return 0;
      let n = 0;
      for (const [k, v] of Object.entries(pendingData)) {
        const isSources = k.endsWith("_sources");
        const oldVal = loadedData.value?.[k];
        const newEmpty = isEmptyValue(v);
        const oldEmpty = isEmptyValue(oldVal);
        if (newEmpty && oldEmpty) continue;
        if (isSources) {
          if (JSON.stringify(v ?? []) !== JSON.stringify(oldVal ?? [])) n++;
        } else if (
          stringifyForCompare(newEmpty ? null : v) !==
          stringifyForCompare(oldVal)
        ) {
          n++;
        }
      }
      for (const key of Object.keys(pendingStatements)) {
        n += pendingStatements[key].ops?.length ?? 0;
      }
      return n;
    });
    const hasChanges = computed(() => pendingCount.value > 0);

    const isValidQid = computed(() => {
      const q = qidInput.value.trim();
      return q && /^Q\d+$/i.test(q);
    });

    function resetForm() {
      loadedData.value = null;
      Object.keys(pendingData).forEach((k) => {
        delete pendingData[k];
      });
      Object.keys(pendingStatements).forEach((k) => {
        delete pendingStatements[k];
      });
      clearSignal.value++;
      if (selectedEntity.value) {
        console.log("resetForm - initializing fields with default values");
        selectedEntity.value.fields.forEach((f) => {
          if (f.field_type === "statement_list") return;
          // Use default_value if available, otherwise use empty string or list
          const defaultVal = f.default_value !== undefined ? f.default_value : (f.field_type === "list" || f.field_type === "sitelink" ? [] : "");
          console.log(`Setting field ${f.name} to default:`, defaultVal, "(from default_value:", f.default_value, ")");
          pendingData[f.name] = defaultVal;
          if (f.supports_references) {
            pendingData[`${f.name}_sources`] = [];
          }
        });
      }
      loadError.value = "";
      success.value = "";
      sitelinkWarnings.value = [];
    }

    let initializing = false;

    watch(selectedEntityName, () => {
      qidInput.value = "";
      isNew.value = false;
      resetForm();
      if (!initializing && selectedEntityName.value) {
        pushFormUrl(selectedEntityName.value.toLowerCase());
      }
    });

    // Re-apply a freshly loaded/saved entity to the form: set it as the loaded baseline, clear and
    // repopulate the simple-field pendingData from it, and bump clearSignal so each
    // StatementListEditor reloads its rows from the server. Shared by load() and onSaved() so the
    // whole form (fields, sources, statement tables) always reflects the persisted item.
    function applyEntity(data) {
      loadedData.value = data;
      Object.keys(pendingStatements).forEach((k) => {
        delete pendingStatements[k];
      });
      clearSignal.value++;
      Object.keys(pendingData).forEach((k) => {
        delete pendingData[k];
      });
      if (!data) return;
      (selectedEntity.value?.fields ?? []).forEach((f) => {
        if (f.field_type === "statement_list") return;
        // Use data value if present, otherwise use default_value if available, otherwise use empty
        const dataVal = data[f.name];
        const defaultVal = f.default_value !== undefined ? f.default_value : (f.field_type === "list" || f.field_type === "sitelink" ? [] : "");
        console.log(`applyEntity - field ${f.name}: data value =`, dataVal, `default_value =`, f.default_value, `using =`, dataVal ?? defaultVal);
        pendingData[f.name] = dataVal ?? defaultVal;
        if (f.supports_references) {
          pendingData[`${f.name}_sources`] = data[`${f.name}_sources`] ?? [];
        }
      });
    }

    async function load() {
      if (!selectedEntity.value || !qidInput.value.trim()) return;
      // Laden schliesst alle Suchergebnis-Listen (FactGrid + Wikidata + GND + lokale Daten)
      closeFgSearch();
      closeWdSearch();
      closeGndSearch();
      closeLdSearch();
      // Loading an existing item ends the "new entity from dump row" context.
      clearLdInfo();
      loadLoading.value = true;
      loadError.value = "";
      sitelinkWarnings.value = [];
      try {
        const prefix = selectedEntity.value.endpoint_prefix;
        const data = await apiFetch(`${prefix}/${qidInput.value.trim()}`);
        if (!data) return;
        isNew.value = false;
        pushFormUrl(
          selectedEntityName.value.toLowerCase(),
          qidInput.value.trim(),
        );
        applyEntity(data);
      } catch (e) {
        loadError.value = e.message;
      } finally {
        loadLoading.value = false;
      }
    }

    function openExternalSearch(source) {
      // Prioritaet: Label (textueller Name) > SearchText (Eingabe) > QID > leerer String
      const query = qidLabel.value.trim() || searchText.value.trim() || qidInput.value.trim();
      
      if (!query) return;

      const urls = {
        gnd: `https://lobid.org/gnd/search?q=${encodeURIComponent(query)}`,
        wbis: `https://www.degruyterbrill.com/de/database/wbis/search?query=((${encodeURIComponent(query)}))&databases=AFBA~ABA~AIBA~ANZOBA~BABA~BACHR~BAB~BAA~BAMA~BBA~CABA~CBA~CSBA~ABF~DBA~GBA~UBA~IBA~ABI~JABA~JBA~KBA~PAB~RSUBA~SBA~SEABA~SOBA~ABEPI~TBA&keywordTypesAndValues=&matchAnyTerm=false`,
        bio: `https://www.deutsche-biographie.de/search?name=${encodeURIComponent(query)}`,
        wiki: `https://de.wikipedia.org/w/index.php?search=${encodeURIComponent(query)}`,
      };
      window.open(urls[source], "_blank");
    }

    async function runSearches() {
      // Alle Suchen (FactGrid + Wikidata + GND + lokale Daten) parallel asynchron ausloesen
      clearLdInfo();
      await Promise.all([searchExternal(), searchLocal(), searchGnd(), searchLocalData()]);
    }

    async function searchExternal(fixedQuery) {
      // Priorität: fester Query (Reload) > searchText (aus dem search-wrap) > qidLabel > qidInput
      const preset = typeof fixedQuery === "string" ? fixedQuery.trim() : "";
      const query = preset || searchText.value.trim() || qidLabel.value.trim() || qidInput.value.trim();
      if (!query) return;

      wdSearchQuery.value = query;
      wdSearchActive.value = true;
      searchCollapsed.wd = false;
      wdSearchLoading.value = true;
      wdSearchError.value = "";
      wdImportError.value = "";
      wdResults.value = [];
      try {
        const data = await apiFetch(
          `/api/wikidata-search?q=${encodeURIComponent(query)}&limit=20&language=${locale.value}`,
        );
        wdResults.value = data.results || [];
        wdContinue.value = data.continue ?? null;
        wdTotalHits.value = data.totalhits ?? 0;
      } catch (e) {
        wdSearchError.value = e.message || t("search_failed");
        wdResults.value = [];
      } finally {
        wdSearchLoading.value = false;
      }
    }

    function closeWdSearch() {
      wdSearchActive.value = false;
      wdResults.value = [];
      wdSearchError.value = "";
      wdImportError.value = "";
      wdSearchQuery.value = "";
      wdContinue.value = null;
      wdTotalHits.value = 0;
    }

    async function loadMoreWd() {
      if (wdContinue.value == null || wdLoadingMore.value) return;
      wdLoadingMore.value = true;
      wdSearchError.value = "";
      try {
        const data = await apiFetch(
          `/api/wikidata-search?q=${encodeURIComponent(wdSearchQuery.value)}&limit=20&language=${locale.value}&sroffset=${wdContinue.value}`,
        );
        wdResults.value = wdResults.value.concat(data.results || []);
        wdContinue.value = data.continue ?? null;
        wdTotalHits.value = data.totalhits ?? wdTotalHits.value;
      } catch (e) {
        wdSearchError.value = e.message || t("search_failed");
      } finally {
        wdLoadingMore.value = false;
      }
    }

    async function searchLocal(fixedQuery) {
      // Priorität: fester Query (Reload) > searchText (aus dem search-wrap) > qidLabel > qidInput
      const preset = typeof fixedQuery === "string" ? fixedQuery.trim() : "";
      const query = preset || searchText.value.trim() || qidLabel.value.trim() || qidInput.value.trim();
      if (!query) return;

      fgSearchQuery.value = query;
      fgSearchActive.value = true;
      searchCollapsed.fg = false;
      fgSearchLoading.value = true;
      fgSearchError.value = "";
      fgResults.value = [];
      try {
        const data = await apiFetch(
          `/api/entity-search?q=${encodeURIComponent(query)}&limit=20&language=${locale.value}`,
        );
        fgResults.value = data.results || [];
        fgContinue.value = data.continue ?? null;
        fgTotalHits.value = data.totalhits ?? 0;
      } catch (e) {
        fgSearchError.value = e.message || t("search_failed");
        fgResults.value = [];
      } finally {
        fgSearchLoading.value = false;
      }
    }

    function closeFgSearch() {
      fgSearchActive.value = false;
      fgResults.value = [];
      fgSearchError.value = "";
      fgSearchQuery.value = "";
      fgContinue.value = null;
      fgTotalHits.value = 0;
    }

    async function loadMoreFg() {
      if (fgContinue.value == null || fgLoadingMore.value) return;
      fgLoadingMore.value = true;
      fgSearchError.value = "";
      try {
        const data = await apiFetch(
          `/api/entity-search?q=${encodeURIComponent(fgSearchQuery.value)}&limit=20&language=${locale.value}&sroffset=${fgContinue.value}`,
        );
        fgResults.value = fgResults.value.concat(data.results || []);
        fgContinue.value = data.continue ?? null;
        fgTotalHits.value = data.totalhits ?? fgTotalHits.value;
      } catch (e) {
        fgSearchError.value = e.message || t("search_failed");
      } finally {
        fgLoadingMore.value = false;
      }
    }

    async function loadFg(result) {
      if (fgLoadingId.value || loadLoading.value) return;
      fgLoadingId.value = result.id;
      try {
        qidInput.value = result.id;
        await load();
      } finally {
        fgLoadingId.value = null;
      }
    }

    async function searchGnd(fixedQuery) {
      // Priorität: fester Query (Reload) > searchText (aus dem search-wrap) > qidLabel > qidInput
      const preset = typeof fixedQuery === "string" ? fixedQuery.trim() : "";
      const query = preset || searchText.value.trim() || qidLabel.value.trim() || qidInput.value.trim();
      if (!query) return;

      gndSearchQuery.value = query;
      gndSearchActive.value = true;
      searchCollapsed.gnd = false;
      gndSearchLoading.value = true;
      gndSearchError.value = "";
      gndResults.value = [];
      try {
        const data = await apiFetch(
          `/api/gnd-search?q=${encodeURIComponent(query)}&limit=20`,
        );
        gndResults.value = data.results || [];
        gndContinue.value = data.continue ?? null;
        gndTotalHits.value = data.totalhits ?? 0;
      } catch (e) {
        gndSearchError.value = e.message || t("search_failed");
        gndResults.value = [];
      } finally {
        gndSearchLoading.value = false;
      }
    }

    function closeGndSearch() {
      gndSearchActive.value = false;
      gndResults.value = [];
      gndSearchError.value = "";
      gndSearchQuery.value = "";
      gndContinue.value = null;
      gndTotalHits.value = 0;
    }

    async function loadMoreGnd() {
      if (gndContinue.value == null || gndLoadingMore.value) return;
      gndLoadingMore.value = true;
      gndSearchError.value = "";
      try {
        const data = await apiFetch(
          `/api/gnd-search?q=${encodeURIComponent(gndSearchQuery.value)}&limit=20&sroffset=${gndContinue.value}`,
        );
        gndResults.value = gndResults.value.concat(data.results || []);
        gndContinue.value = data.continue ?? null;
        gndTotalHits.value = data.totalhits ?? gndTotalHits.value;
      } catch (e) {
        gndSearchError.value = e.message || t("search_failed");
      } finally {
        gndLoadingMore.value = false;
      }
    }

    async function importGnd(result) {
      if (gndImportingId.value) return;
      gndImportingId.value = result.id;
      gndImportError.value = "";
      try {
        const res = await apiPost(`/gnd/import/${encodeURIComponent(result.id)}`);
        if (!res || res.error) {
          throw new Error(res?.message || t("gnd_import_failed"));
        }
        closeGndSearch();
        qidInput.value = res.target_id;
        await load();
        let msg = res.status === "existing"
          ? t("gnd_import_existing", { gnd: res.gnd_id, qid: res.target_id })
          : t("gnd_import_success", { gnd: res.gnd_id, qid: res.target_id });
        const missing = res.missing?.length ?? 0;
        if (missing > 0) {
          msg += " - " + t("gnd_import_missing", { count: missing });
        }
        success.value = msg;
        setTimeout(() => { success.value = ""; }, 10000);
      } catch (e) {
        gndImportError.value = e.message || t("gnd_import_failed");
      } finally {
        gndImportingId.value = null;
      }
    }

    async function importWd(result) {
      if (wdImportingId.value) return;
      wdImportingId.value = result.id;
      wdImportError.value = "";
      try {
        const res = await apiPost(`/wd/import/${encodeURIComponent(result.id)}`);
        if (!res || res.error) {
          throw new Error(res?.message || t("wd_import_failed"));
        }
        closeWdSearch();
        qidInput.value = res.target_id;
        await load();
        let msg = res.status === "existing"
          ? t("wd_import_existing", { wikidata: res.wikidata_id, qid: res.target_id })
          : t("wd_import_success", { wikidata: res.wikidata_id, qid: res.target_id });
        const missingProps = res.missing_properties?.length ?? 0;
        const missingItems = res.missing_items?.length ?? 0;
        if (missingProps + missingItems > 0) {
          msg += " - " + t("wd_import_missing", { props: missingProps, items: missingItems });
        }
        success.value = msg;
        setTimeout(() => { success.value = ""; }, 10000);
      } catch (e) {
        wdImportError.value = e.message || t("wd_import_failed");
      } finally {
        wdImportingId.value = null;
      }
    }

    // --- Local data sources (tabbed "Lokale Daten" search card) ---

    function ldSourceLabel(source) {
      // Tab title for the active locale, falling back to de/en/first entry.
      const labels = source?.labels ?? {};
      return (
        labels[locale.value] ||
        labels.de ||
        labels.en ||
        Object.values(labels)[0] ||
        source?.id ||
        ""
      );
    }

    function ldSourceLabelById(id) {
      return ldSourceLabel(ldSources.value.find((s) => s.id === id));
    }

    const ldActiveResults = computed(() => ldResults[ldActiveTab.value] ?? []);

    const ldAnyResults = computed(() =>
      Object.values(ldResults).some((r) => r.length > 0),
    );

    async function searchLocalData(fixedQuery) {
      // Priorität: fester Query (Reload) > searchText (aus dem search-wrap) > qidLabel > qidInput.
      // Ein explizit übergebener (auch leerer) String gilt als fester Query:
      // leer bedeutet "alle Daten aller lokalen Files ohne Suchfilter listen".
      const isFixed = typeof fixedQuery === "string";
      const query = isFixed
        ? fixedQuery.trim()
        : searchText.value.trim() || qidLabel.value.trim() || qidInput.value.trim();
      if (!isFixed && !query) return;

      ldSearchQuery.value = query;
      ldSearchActive.value = true;
      ldShowAll.value = isFixed && !query;
      searchCollapsed.ld = false;
      ldSearchLoading.value = true;
      ldSearchError.value = "";
      Object.keys(ldResults).forEach((k) => { delete ldResults[k]; });
      Object.keys(ldTotalHits).forEach((k) => { delete ldTotalHits[k]; });
      ldFilter.value = "";
      ldSortField.value = "";
      ldExpandedId.value = null;
      try {
        // One request searches ALL sources; the response is grouped per source.
        const data = await apiFetch(
          query
            ? `/api/local-data-search?q=${encodeURIComponent(query)}&limit=50`
            : `/api/local-data-search?limit=500`,
        );
        for (const s of data.sources ?? []) {
          ldResults[s.id] = s.results ?? [];
          ldTotalHits[s.id] = s.totalhits ?? 0;
        }
        // Keep the current tab if it still exists, else switch to the first.
        const ids = (data.sources ?? []).map((s) => s.id);
        if (!ids.includes(ldActiveTab.value)) {
          ldActiveTab.value = ids[0] ?? ldSources.value[0]?.id ?? "";
        }
      } catch (e) {
        ldSearchError.value = e.message || t("search_failed");
      } finally {
        ldSearchLoading.value = false;
      }
    }

    function closeLdSearch() {
      ldSearchActive.value = false;
      ldShowAll.value = false;
      Object.keys(ldResults).forEach((k) => { delete ldResults[k]; });
      Object.keys(ldTotalHits).forEach((k) => { delete ldTotalHits[k]; });
      ldSearchError.value = "";
      ldSearchQuery.value = "";
      ldFilter.value = "";
      ldFilterOpen.value = false;
      ldSortField.value = "";
      ldExpandedId.value = null;
    }

    function showAllLocalData() {
      // Button "Lokale Daten zeigen": schliesst die anderen Such-Cards
      // (FactGrid/Wikidata/GND), oeffnet nur die Lokale-Daten-Card und listet
      // alle Eintraege aller lokalen Files ohne Suchfilter.
      clearLdInfo();
      closeFgSearch();
      closeWdSearch();
      closeGndSearch();
      searchLocalData("");
    }

    function selectLdTab(id) {
      ldActiveTab.value = id;
      ldExpandedId.value = null;
      ldFilter.value = "";
      // Spalten unterscheiden sich je Quelle — Sortierfeld zuruecksetzen.
      ldSortField.value = "";
    }

    // Results of the active tab after applying the client-side filter
    // (case-insensitive substring match across label, ids and all field
    // values of the row).
    const ldFilteredResults = computed(() => {
      const needle = ldFilter.value.trim().toLowerCase();
      if (!needle) return ldActiveResults.value;
      return ldActiveResults.value.filter((r) =>
        [r.label, r.description, r.id, r.qid, r.gnd, r.wikidata,
          ...Object.values(r.fields ?? {})]
          .filter(Boolean)
          .some((v) => String(v).toLowerCase().includes(needle)),
      );
    });

    // Sortable fields of the active tab: the standard display fields plus
    // every column present in the tab's rows (columns differ per source).
    const ldSortFields = computed(() => {
      const cols = new Set();
      for (const r of ldActiveResults.value) {
        for (const k of Object.keys(r.fields ?? {})) cols.add(k);
      }
      return ["label", "id", "qid", ...[...cols].sort((a, b) => a.localeCompare(b))];
    });

    function ldSortFieldLabel(field) {
      if (field === "label") return t("local_data_sort_label");
      if (field === "id") return t("local_data_sort_id");
      if (field === "qid") return t("local_data_sort_qid");
      return field;
    }

    function ldSortValue(r, field) {
      if (field === "label" || field === "id" || field === "qid") return r[field];
      return r.fields?.[field];
    }

    // Filtered results of the active tab, sorted by the chosen field.
    // `numeric: true` orders QIDs and IDs naturally (Q9 before Q10);
    // empty values always sort to the end, regardless of direction.
    const ldSortedResults = computed(() => {
      const list = ldFilteredResults.value;
      const field = ldSortField.value;
      if (!field) return list;
      const dir = ldSortAsc.value ? 1 : -1;
      return [...list].sort((a, b) => {
        const va = ldSortValue(a, field) ?? "";
        const vb = ldSortValue(b, field) ?? "";
        if (!va && !vb) return 0;
        if (!va) return 1;
        if (!vb) return -1;
        return (
          dir *
          String(va).localeCompare(String(vb), undefined, {
            numeric: true,
            sensitivity: "base",
          })
        );
      });
    });

    function toggleLdDetails(result) {
      // Chevron rechts der Description-Zeile: klappt die vollen Felddaten
      // des Eintrags direkt in der Search-Card auf (erneut klicken schliesst).
      ldExpandedId.value = ldExpandedId.value === result.id ? null : result.id;
    }

    async function loadLd(result) {
      if (ldLoadingId.value || loadLoading.value) return;
      ldLoadingId.value = result.id;
      try {
        qidInput.value = result.qid;
        await load();
      } finally {
        ldLoadingId.value = null;
      }
    }

    function searchLdAgain(result) {
      // Ein Treffer ohne FactGrid_QID: das Label als neuen Sucheinstieg
      // verwenden — loest erneut Suchen in FactGrid/Wikidata/GND und in
      // allen lokalen Daten aus.
      const term = (result.label || "").trim();
      if (!term) return;
      searchText.value = term;
      runSearches();
    }

    function startNewFromLd(result) {
      // "Neu" auf einem Dump-Eintrag ohne FactGrid_QID: neue Entitaet starten
      // und die XLS-Zeile waehrend der Bearbeitung im verschiebbaren Info-Modal
      // bereithalten.
      closeFgSearch();
      closeWdSearch();
      closeGndSearch();
      closeLdSearch();
      startNew();
      ldInfoEntry.value = { ...result, sourceLabel: ldSourceLabelById(result.source) };
      ldInfoOpen.value = true;
    }

    function openLdInfo() {
      if (ldInfoEntry.value) ldInfoOpen.value = true;
    }

    function clearLdInfo() {
      // Der Rail-Button "Daten zu … zeigen" und das Info-Modal gehoeren zum
      // Dump-Eintrag eines mit "Neu" gestarteten Datensatzes; eine neue
      // Suche, "Neu" oder "Lokale Daten zeigen" beendet diesen Kontext.
      ldInfoEntry.value = null;
      ldInfoOpen.value = false;
    }

    async function startEditLd(result) {
      // Direktes Bearbeiten eines lokalen Datensatzes: Rohwerte der Zeile
      // laden (alle Spalten inkl. leerer, unformatiert — die Suchergebnis-
      // `fields` sind anzeigenformatiert und lassen Leerzellen weg) und das
      // Edit-Modal mit Input-Feldern oeffnen.
      ldEditError.value = "";
      try {
        const row = await apiFetch(
          `/api/local-data/row?dataset_id=${encodeURIComponent(result.dataset_id)}` +
            `&row_key=${encodeURIComponent(result.row_key)}`,
        );
        if (!row) return;
        ldEditEntry.value = {
          dataset_id: row.dataset_id,
          row_key: row.row_key,
          sourceLabel: ldSourceLabelById(result.source),
          fields: row.fields,
        };
        ldEditOpen.value = true;
      } catch (e) {
        ldEditError.value = e.message || t("search_failed");
      }
    }

    async function saveLdEdit(fields) {
      const entry = ldEditEntry.value;
      if (!entry || ldEditSaving.value) return;
      // Nur tatsaechlich geaenderte Spalten uebertragen.
      const changed = {};
      for (const [k, v] of Object.entries(fields)) {
        if ((entry.fields[k] ?? "") !== v) changed[k] = v;
      }
      if (!Object.keys(changed).length) {
        ldEditOpen.value = false;
        return;
      }
      ldEditSaving.value = true;
      ldEditError.value = "";
      try {
        await apiFetch("/api/local-data/row", {
          method: "PATCH",
          body: JSON.stringify({
            dataset_id: entry.dataset_id,
            row_key: entry.row_key,
            fields: changed,
          }),
        });
        ldEditOpen.value = false;
        // Ergebnisliste neu laden, damit Label/Beschreibung/QID der Zeile
        // aktuell sind (die Zeile kann bei geaenderten Werten auch aus dem
        // aktuellen Filter herausfallen — das ist korrekt so).
        if (ldSearchActive.value) {
          await searchLocalData(ldSearchQuery.value);
        }
      } catch (e) {
        ldEditError.value = e.message || t("search_failed");
      } finally {
        ldEditSaving.value = false;
      }
    }

    function startNew() {
      clearLdInfo();
      qidInput.value = "";
      isNew.value = true;
      resetForm();
      if (selectedEntityName.value) {
        pushFormUrl(selectedEntityName.value.toLowerCase(), "new");
      }
    }

    function onPendingChange(fieldName, ops, fieldConfig) {
      if (ops.length === 0) {
        delete pendingStatements[fieldName];
      } else {
        pendingStatements[fieldName] = { ops, field: fieldConfig };
      }
    }

    async function linkLdEntry(qid) {
      // QID-Rückschreibung: nach dem Speichern einer aus einem lokalen
      // Datensatz gestarteten neuen Entität die QID in der lokalen
      // Datenschicht (SQLite) verlinken, damit der Datensatz sofort und
      // restart-fest QID/„Laden" zeigt. Der Kontext (dataset_id + row_key)
      // reist seit startNewFromLd im ldInfoEntry mit.
      const entry = ldInfoEntry.value;
      if (!entry?.dataset_id || !entry?.row_key || !qid) return;
      try {
        const updated = await apiPost("/api/local-data/link", {
          dataset_id: entry.dataset_id,
          row_key: entry.row_key,
          qid,
        });
        if (!updated) return;
        // Offene Ergebnisliste patchen (falls noch eine offen ist) …
        const list = ldResults[entry.dataset_id];
        if (Array.isArray(list)) {
          const idx = list.findIndex((r) => r.row_key === entry.row_key);
          if (idx >= 0) list[idx] = updated;
        }
        // … und den Info-Modal-Kontext aktualisieren.
        ldInfoEntry.value = { ...entry, ...updated, sourceLabel: entry.sourceLabel };
      } catch (e) {
        // Der Link darf den Speicher-Flow nicht brechen; die nächste Suche
        // liest die DB ohnehin neu.
        console.warn("Local data link write-back failed:", e);
      }
    }

    function onSaved(entity, warnings = []) {
      const wasNew = isNew.value;
      isNew.value = false;
      applyEntity(entity);
      if (entity?.qid) {
        qidInput.value = entity.qid;
        history.replaceState(
          null,
          "",
          `/form/${selectedEntityName.value.toLowerCase()}/${entity.qid}`,
        );
      }
      success.value = t("entity_saved", { qid: entity?.qid ?? "(unknown)" });
      sitelinkWarnings.value = Array.isArray(warnings) ? warnings : [];
      setTimeout(() => {
        success.value = "";
        sitelinkWarnings.value = [];
      }, 5000);
      // Nur beim Anlegen (nicht beim Bearbeiten eines geladenen Items) und
      // nur wenn der Kontext aus startNewFromLd stammt (ldInfoEntry gesetzt).
      if (wasNew && entity?.qid) {
        linkLdEntry(entity.qid);
      }
    }

    function logout() {
      localStorage.removeItem("token");
      emit("logout");
    }

    function goHome() {
      // Reset all state and navigate to the root path — a full "refresh" of the app view.
      closeFgSearch();
      closeWdSearch();
      closeGndSearch();
      closeLdSearch();
      clearLdInfo();
      selectedEntityName.value = "";
      qidInput.value = "";
      qidLabel.value = "";
      searchText.value = "";
      loadedData.value = null;
      isNew.value = false;
      loadError.value = "";
      success.value = "";
      sitelinkWarnings.value = [];
      Object.keys(pendingData).forEach((k) => { delete pendingData[k]; });
      Object.keys(pendingStatements).forEach((k) => { delete pendingStatements[k]; });
      history.pushState(null, "", "/");
    }

    // --- Rail width resizing ---
    const isResizingRail = ref(false);

    function startRailResize(e) {
      e.preventDefault();
      isResizingRail.value = true;
      document.addEventListener("mousemove", onRailResize);
      document.addEventListener("mouseup", stopRailResize);
    }

    function onRailResize(e) {
      if (!isResizingRail.value) return;
      const layout = document.querySelector(".editor-layout");
      if (!layout) return;
      const rect = layout.getBoundingClientRect();
      const padLeft = parseFloat(getComputedStyle(layout).paddingLeft) || 0;
      const raw = e.clientX - rect.left - padLeft;
      const w = Math.max(200, Math.min(600, raw));
      layout.style.gridTemplateColumns = `${w}px 1fr`;
    }

    function stopRailResize() {
      isResizingRail.value = false;
      document.removeEventListener("mousemove", onRailResize);
      document.removeEventListener("mouseup", stopRailResize);
    }

    // --- Rail collapse / expand ---
    const isRailCollapsed = ref(false);
    const lastRailWidth = ref(280);

    function toggleRail() {
      const layout = document.querySelector(".editor-layout");
      if (!layout) return;
      if (isRailCollapsed.value) {
        layout.style.gridTemplateColumns = `${lastRailWidth.value}px 1fr`;
        isRailCollapsed.value = false;
      } else {
        const cols = getComputedStyle(layout).gridTemplateColumns;
        const w = parseFloat(cols.split(" ")[0]) || 280;
        lastRailWidth.value = w;
        layout.style.gridTemplateColumns = "1fr";
        isRailCollapsed.value = true;
      }
    }

    // --- Search card height resizing (handle at the bottom edge) ---
    const resizingSearch = ref(null);

    function startSearchResize(e, key) {
      e.preventDefault();
      resizingSearch.value = key;
      document.addEventListener("mousemove", onSearchResize);
      document.addEventListener("mouseup", stopSearchResize);
    }

    function onSearchResize(e) {
      const key = resizingSearch.value;
      if (!key) return;
      const card = document.querySelector(`.${key}-search-results`);
      if (!card) return;
      const rect = card.getBoundingClientRect();
      const maxH = window.innerHeight - rect.top - 60;
      const h = Math.max(140, Math.min(maxH, e.clientY - rect.top));
      card.style.setProperty("--search-h", `${h}px`);
    }

    function stopSearchResize() {
      resizingSearch.value = null;
      document.removeEventListener("mousemove", onSearchResize);
      document.removeEventListener("mouseup", stopSearchResize);
    }

    onMounted(async () => {
      // Tab titles for the local data card come from the public config.
      getConfig()
        .then((cfg) => {
          ldSources.value = cfg?.local_data_sources ?? [];
          if (!ldActiveTab.value && ldSources.value.length) {
            ldActiveTab.value = ldSources.value[0].id;
          }
        })
        .catch(() => { /* keep the card usable without tab titles */ });
      const parsed = parseFormUrl();
      if (!parsed?.entitySlug) return;
      const match = entities.value.find(
        (e) => e.name.toLowerCase() === parsed.entitySlug.toLowerCase(),
      );
      if (!match) return;
      initializing = true;
      selectedEntityName.value = match.name;
      await nextTick();
      initializing = false;
      if (parsed.action === "new") {
        startNew();
      } else if (parsed.action) {
        qidInput.value = parsed.action;
        await load();
      }
    });

    return {
      entities,
      selectedEntityName,
      selectedEntity,
      simpleFields,
      statementFields,
      qidInput,      
      qidLabel,
      searchText,
      loadedData,
      pendingData,
      isNew,
      loadError,
      loadLoading,
      success,
      sitelinkWarnings,
      commitOpen,
      loadedQid,
      pendingCount,
      hasChanges,
      isValidQid,
      load,
      startNew,
      onSaved,
      logout,
      goHome,
      pendingStatements,
      clearSignal,
      onPendingChange,
      t,
      locale,
      setLocale,
      LANGUAGES,
      openExternalSearch,
      runSearches,
      searchExternal,
      searchLocal,
      closeFgSearch,
      loadMoreFg,
      loadFg,
      fgResults,
      fgSearchLoading,
      fgSearchError,
      fgSearchActive,
      fgSearchQuery,
      fgContinue,
      fgTotalHits,
      fgLoadingMore,
      fgLoadingId,
      searchGnd,
      closeGndSearch,
      loadMoreGnd,
      gndResults,
      gndSearchLoading,
      gndSearchError,
      gndSearchActive,
      gndSearchQuery,
      gndContinue,
      gndTotalHits,
      gndLoadingMore,
      gndImportingId,
      gndImportError,
      importGnd,
      searchLocalData,
      showAllLocalData,
      closeLdSearch,
      selectLdTab,
      ldSourceLabel,
      loadLd,
      searchLdAgain,
      startNewFromLd,
      startEditLd,
      saveLdEdit,
      openLdInfo,
      ldInfoEntry,
      ldInfoOpen,
      ldEditEntry,
      ldEditOpen,
      ldEditSaving,
      ldEditError,
      ldSources,
      ldResults,
      ldTotalHits,
      ldActiveResults,
      ldAnyResults,
      ldActiveTab,
      ldSearchLoading,
      ldSearchError,
      ldSearchActive,
      ldSearchQuery,
      ldLoadingId,
      ldFilter,
      ldFilterOpen,
      ldFilteredResults,
      ldSortField,
      ldSortAsc,
      ldSortFields,
      ldSortFieldLabel,
      ldSortedResults,
      ldExpandedId,
      toggleLdDetails,
      ldShowAll,
      isHttpUrl,
      closeWdSearch,
      loadMoreWd,
      wdResults,
      wdSearchLoading,
      wdSearchError,
      wdSearchActive,
      wdSearchQuery,
      wdContinue,
      wdTotalHits,
      wdLoadingMore,
      wdImportingId,
      wdImportError,
      importWd,
      getEntityLabel,
      isResizingRail,
      startRailResize,
      isRailCollapsed,
      toggleRail,
      searchCollapsed,
      resizingSearch,
      startSearchResize,
      copiedKey,
      copyToClipboard,
      };
  },
  template: `
    <div class="app-shell">
      <header class="app-bar">
        <a class="app-bar-title" href="/" @click.prevent="goHome">{{ t('nav_title') }}</a>
        <div class="app-bar-actions">
          <select :value="locale" @change="setLocale($event.target.value)">
            <option v-for="(label, code) in LANGUAGES" :key="code" :value="code">{{ label }}</option>
          </select>
          <button class="commit-btn" :disabled="!hasChanges" @click="commitOpen = true"
                  :title="hasChanges ? t('entity_commit_button') : t('commit_no_changes')">
            <icon name="check" />
            <span>{{ t('entity_commit_button') }}</span>
            <span v-if="pendingCount > 0" class="changes-badge">{{ pendingCount }}</span>
          </button>
          <button class="icon-btn" :title="t('nav_logout')" @click="logout">
            <icon name="logout" />
            <span v-if="username">{{ username }}</span>
          </button>
        </div>
      </header>

      <main class="editor-layout">
        <aside class="rail" :class="{ collapsed: isRailCollapsed }">
          <button class="icon-btn rail-collapse-btn" @click="toggleRail" :title="t('rail_collapse')">
            <icon name="chevronLeft" />
          </button>
          <div class="rail-field">
            <label>{{ t('entity_type_label') }}</label>
            <select v-model="selectedEntityName">
              <option value="">{{ t('entity_type_placeholder') }}</option>
              <option v-for="e in entities" :key="e.name" :value="e.name">{{ getEntityLabel(e) }}</option>
            </select>
          </div>

          <div class="rail-field">
            <label>{{ t('entity_load_label') }}</label>
            <item-search-input
              v-model="qidInput"
              :label="qidLabel"
              :searchText="searchText"
              with-search-action
              :autocomplete="false"
              @update:label="qidLabel = $event"
              @update:searchText="searchText = $event"
              @search="runSearches"
              :disabled="!selectedEntity"
            />
            <button @click="load" :aria-busy="loadLoading" :disabled="!selectedEntity || !isValidQid" style="margin-top: 0.4rem;">
              {{ t('entity_load_button') }}
            </button>
          </div>

          <button class="secondary outline" :disabled="!selectedEntity" @click="startNew">
            {{ t('entity_new_button') }}
          </button>

          <button v-if="ldInfoEntry" class="secondary outline" @click="openLdInfo">
            {{ t('local_data_info_open', { query: ldInfoEntry.label }) }}
          </button>

          <button class="secondary outline" @click="showAllLocalData" :disabled="!ldSources.length">
            {{ t('local_data_show_all') }}
          </button>

          <button class="secondary outline" @click="runSearches">
            {{ t('entity_search_external') }}
          </button>

          <div class="rail-field" id="external-search-btns">
           <label>{{ t('entity_external_search') }}</label>
            <button class="secondary outline" :title="'Suche in GND-Explorer'" @click="openExternalSearch('gnd')" :disabled="!qidLabel.trim() && !qidInput.trim() && !searchText.trim()"><span>GND</span></button>
            <button class="secondary outline" :title="'Suche in WBIS'" @click="openExternalSearch('wbis')" :disabled="!qidLabel.trim() && !qidInput.trim() && !searchText.trim()"><span>WBIS</span></button>
            <button class="secondary outline" :title="'Suche in Deutsche Biografie'" @click="openExternalSearch('bio')" :disabled="!qidLabel.trim() && !qidInput.trim() && !searchText.trim()"><span>Deutsche Biographie</span></button>
            <button class="secondary outline" :title="'Suche in Wikipedia'" @click="openExternalSearch('wiki')" :disabled="!qidLabel.trim() && !qidInput.trim() && !searchText.trim()"><span>Wikipedia</span></button>
          </div>
          <div class="rail-resize-handle" :class="{ dragging: isResizingRail }" @mousedown="startRailResize"></div>
        </aside>

        <section class="main-pane">
          <button v-if="isRailCollapsed" class="icon-btn rail-expand-btn" @click="toggleRail" :title="t('rail_expand')">
            <icon name="chevronRight" />
          </button>
          <div v-if="loadError" class="error-banner">{{ loadError }}</div>
          <div v-if="success" class="success-banner">{{ success }}</div>
          <div v-if="sitelinkWarnings.length" class="warning-banner">
            <strong>{{ t('sitelink_write_warning') }}</strong>
            <ul>
              <li v-for="(w, i) in sitelinkWarnings" :key="i">{{ w }}</li>
            </ul>
          </div>

          <div v-if="fgSearchActive" class="search-card-wrap">
          <div class="card fg-search-results" :class="{ collapsed: searchCollapsed.fg }">
            <div class="fg-search-header">
              <h3>{{ t('factgrid_search_results_heading', { query: fgSearchQuery }) }}</h3>
              <span class="search-header-actions">
                <button class="icon-btn" @click="searchLocal(fgSearchQuery)" :title="t('search_reload')">
                  <icon name="reload" :size="14" />
                </button>
                <button class="icon-btn search-collapse-btn" @click="searchCollapsed.fg = !searchCollapsed.fg" :title="searchCollapsed.fg ? t('panel_expand') : t('panel_collapse')">
                  <icon name="chevron" :size="14" :class="{ 'chevron-up': !searchCollapsed.fg }" />
                </button>
                <button class="icon-btn" @click="closeFgSearch" :title="t('search_cancel')">
                  <icon name="x" />
                </button>
              </span>
            </div>
            <div class="search-body">
            <p v-if="fgSearchLoading" class="fg-search-status">{{ t('factgrid_search_loading') }}</p>
            <p v-else-if="fgSearchError" class="fg-search-status error">{{ fgSearchError }}</p>
            <p v-else-if="!fgResults.length" class="fg-search-status">{{ t('factgrid_search_no_results') }}</p>
            <ul v-else class="fg-result-list">
              <li v-for="r in fgResults" :key="r.id" class="fg-result-item">
                <div class="fg-result-link">
                  <a :href="'https://database.factgrid.de/entity/' + r.id" target="_blank" rel="noopener noreferrer" class="fg-result-label-link">
                    <span class="fg-result-label">{{ r.label }}</span>
                  </a>
                  <button class="icon-btn result-copy-btn" type="button"
                          @click="copyToClipboard('fg-label-' + r.id, r.label || r.id)"
                          :title="t('result_copy_label')">
                    <icon :name="copiedKey === 'fg-label-' + r.id ? 'check' : 'copy'" :size="13" />
                  </button>
                  <span class="fg-result-id" @dblclick="copyToClipboard('fg-id-' + r.id, r.id)"
                        :title="t('result_copy_id_hint')">({{ r.id }})</span>
                </div>
                <span v-if="r.description" class="fg-result-desc">{{ r.description }}</span>
                <button class="secondary outline fg-load-btn"
                        :disabled="!selectedEntity || fgLoadingId !== null || loadLoading"
                        @click="loadFg(r)">
                  {{ fgLoadingId === r.id ? t("factgrid_loading_item") : t("entity_load_button") }}
                </button>
              </li>
            </ul>
            <div v-if="fgResults.length" class="fg-search-footer">
              <span class="fg-search-count">{{ t('factgrid_search_count', { shown: fgResults.length, total: fgTotalHits }) }}</span>
              <button v-if="fgContinue !== null" class="secondary outline" :disabled="fgLoadingMore" @click="loadMoreFg">
                {{ fgLoadingMore ? t('factgrid_search_loading') : t('factgrid_search_load_more') }}
              </button>
            </div>
            </div>
          </div>
          <div v-if="!searchCollapsed.fg" class="search-resize-handle" :class="{ dragging: resizingSearch === 'fg' }" @mousedown="startSearchResize($event, 'fg')"></div>
          </div>

          <div v-if="wdSearchActive" class="search-card-wrap">
          <div class="card wd-search-results" :class="{ collapsed: searchCollapsed.wd }">
            <div class="wd-search-header">
              <h3>{{ t('wikidata_search_results_heading', { query: wdSearchQuery }) }}</h3>
              <span class="search-header-actions">
                <button class="icon-btn" @click="searchExternal(wdSearchQuery)" :title="t('search_reload')">
                  <icon name="reload" :size="14" />
                </button>
                <button class="icon-btn search-collapse-btn" @click="searchCollapsed.wd = !searchCollapsed.wd" :title="searchCollapsed.wd ? t('panel_expand') : t('panel_collapse')">
                  <icon name="chevron" :size="14" :class="{ 'chevron-up': !searchCollapsed.wd }" />
                </button>
                <button class="icon-btn" @click="closeWdSearch" :title="t('search_cancel')">
                  <icon name="x" />
                </button>
              </span>
            </div>
            <div class="search-body">
            <p v-if="wdSearchLoading" class="wd-search-status">{{ t('wikidata_search_loading') }}</p>
            <p v-else-if="wdSearchError" class="wd-search-status error">{{ wdSearchError }}</p>
            <p v-if="wdImportError" class="wd-search-status error">{{ wdImportError }}</p>
            <p v-else-if="!wdResults.length" class="wd-search-status">{{ t('wikidata_search_no_results') }}</p>
            <ul v-else class="wd-result-list">
              <li v-for="r in wdResults" :key="r.id" class="wd-result-item">
                <div class="wd-result-link">
                  <a :href="'https://www.wikidata.org/wiki/' + r.id" target="_blank" rel="noopener noreferrer" class="wd-result-label-link">
                    <span class="wd-result-label">{{ r.label }}</span>
                  </a>
                  <button class="icon-btn result-copy-btn" type="button"
                          @click="copyToClipboard('wd-label-' + r.id, r.label || r.id)"
                          :title="t('result_copy_label')">
                    <icon :name="copiedKey === 'wd-label-' + r.id ? 'check' : 'copy'" :size="13" />
                  </button>
                  <span class="wd-result-id" @dblclick="copyToClipboard('wd-id-' + r.id, r.id)"
                        :title="t('result_copy_id_hint')">({{ r.id }})</span>
                </div>
                <span v-if="r.description" class="wd-result-desc">{{ r.description }}</span>
                <button class="secondary outline wd-import-btn"
                        :disabled="wdImportingId !== null"
                        @click="importWd(r)">
                  {{ wdImportingId === r.id ? t("wd_import_running") : t("wd_import_button") }}
                </button>
              </li>
            </ul>
            <div v-if="wdResults.length" class="wd-search-footer">
              <span class="wd-search-count">{{ t('wikidata_search_count', { shown: wdResults.length, total: wdTotalHits }) }}</span>
              <button v-if="wdContinue !== null" class="secondary outline" :disabled="wdLoadingMore" @click="loadMoreWd">
                {{ wdLoadingMore ? t('wikidata_search_loading') : t('wikidata_search_load_more') }}
              </button>
            </div>
            </div>
          </div>
          <div v-if="!searchCollapsed.wd" class="search-resize-handle" :class="{ dragging: resizingSearch === 'wd' }" @mousedown="startSearchResize($event, 'wd')"></div>
          </div>

          <div v-if="gndSearchActive" class="search-card-wrap">
          <div class="card gnd-search-results" :class="{ collapsed: searchCollapsed.gnd }">
            <div class="gnd-search-header">
              <h3>{{ t('gnd_search_results_heading', { query: gndSearchQuery }) }}</h3>
              <span class="search-header-actions">
                <button class="icon-btn" @click="searchGnd(gndSearchQuery)" :title="t('search_reload')">
                  <icon name="reload" :size="14" />
                </button>
                <button class="icon-btn search-collapse-btn" @click="searchCollapsed.gnd = !searchCollapsed.gnd" :title="searchCollapsed.gnd ? t('panel_expand') : t('panel_collapse')">
                  <icon name="chevron" :size="14" :class="{ 'chevron-up': !searchCollapsed.gnd }" />
                </button>
                <button class="icon-btn" @click="closeGndSearch" :title="t('search_cancel')">
                  <icon name="x" />
                </button>
              </span>
            </div>
            <div class="search-body">
            <p v-if="gndSearchLoading" class="gnd-search-status">{{ t('gnd_search_loading') }}</p>
            <p v-else-if="gndSearchError" class="gnd-search-status error">{{ gndSearchError }}</p>
            <p v-if="gndImportError" class="gnd-search-status error">{{ gndImportError }}</p>
            <p v-else-if="!gndResults.length && !gndSearchLoading && !gndSearchError" class="gnd-search-status">{{ t('gnd_search_no_results') }}</p>
            <ul v-else-if="gndResults.length" class="gnd-result-list">
              <li v-for="r in gndResults" :key="r.id" class="gnd-result-item">
                <div class="gnd-result-link">
                  <a :href="'https://lobid.org/gnd/' + r.id" target="_blank" rel="noopener noreferrer" class="gnd-result-label-link">
                    <span class="gnd-result-label">{{ r.label }}</span>
                  </a>
                  <button class="icon-btn result-copy-btn" type="button"
                          @click="copyToClipboard('gnd-label-' + r.id, r.label || r.id)"
                          :title="t('result_copy_label')">
                    <icon :name="copiedKey === 'gnd-label-' + r.id ? 'check' : 'copy'" :size="13" />
                  </button>
                  <span class="gnd-result-id" @dblclick="copyToClipboard('gnd-id-' + r.id, r.id)"
                        :title="t('result_copy_id_hint')">({{ r.id }})</span>
                </div>
                <span v-if="r.types && r.types.length" class="gnd-result-types">
                  <span v-for="ty in r.types" :key="ty" class="gnd-type-chip">{{ ty }}</span>
                </span>
                <button class="secondary outline gnd-import-btn"
                        :disabled="gndImportingId !== null"
                        @click="importGnd(r)">
                  {{ gndImportingId === r.id ? t("gnd_import_running") : t("gnd_import_button") }}
                </button>
                <span v-if="r.life_dates || (r.professions && r.professions.length)" class="gnd-result-meta">
                  {{ [r.life_dates, (r.professions || []).join(", ")].filter(Boolean).join(" · ") }}
                </span>
                <span v-if="r.bio" class="gnd-result-desc">{{ r.bio }}</span>
              </li>
            </ul>
            <div v-if="gndResults.length" class="gnd-search-footer">
              <span class="gnd-search-count">{{ t('gnd_search_count', { shown: gndResults.length, total: gndTotalHits }) }}</span>
              <button v-if="gndContinue !== null" class="secondary outline" :disabled="gndLoadingMore" @click="loadMoreGnd">
                {{ gndLoadingMore ? t('gnd_search_loading') : t('gnd_search_load_more') }}
              </button>
            </div>
            </div>
          </div>
          <div v-if="!searchCollapsed.gnd" class="search-resize-handle" :class="{ dragging: resizingSearch === 'gnd' }" @mousedown="startSearchResize($event, 'gnd')"></div>
          </div>

          <div v-if="ldSearchActive" class="search-card-wrap">
          <div class="card ld-search-results" :class="{ collapsed: searchCollapsed.ld, 'full-height': ldShowAll }">
            <div class="ld-search-header">
              <h3>{{ ldSearchQuery ? t('local_data_search_results_heading', { query: ldSearchQuery }) : t('local_data_all_heading') }}</h3>
              <span class="search-header-actions">
                <button class="icon-btn" @click="ldFilterOpen = !ldFilterOpen" :title="t('local_data_filter_toggle')">
                  <icon name="search" :size="14" />
                </button>
                <button class="icon-btn" @click="searchLocalData(ldSearchQuery)" :title="t('search_reload')">
                  <icon name="reload" :size="14" />
                </button>
                <button class="icon-btn search-collapse-btn" @click="searchCollapsed.ld = !searchCollapsed.ld" :title="searchCollapsed.ld ? t('panel_expand') : t('panel_collapse')">
                  <icon name="chevron" :size="14" :class="{ 'chevron-up': !searchCollapsed.ld }" />
                </button>
                <button class="icon-btn" @click="closeLdSearch" :title="t('search_cancel')">
                  <icon name="x" />
                </button>
              </span>
            </div>
            <div v-if="ldSources.length" class="ld-tabs" role="tablist">
              <button
                v-for="s in ldSources"
                :key="s.id"
                type="button"
                role="tab"
                class="ld-tab"
                :class="{ active: ldActiveTab === s.id }"
                :aria-selected="ldActiveTab === s.id"
                @click="selectLdTab(s.id)"
              >
                {{ ldSourceLabel(s) }}
                <span v-if="ldTotalHits[s.id] != null" class="ld-tab-count">{{ ldTotalHits[s.id] }}</span>
              </button>
              <span v-if="ldActiveResults.length" class="ld-sort-controls">
                <select
                  v-model="ldSortField"
                  class="ld-sort-select"
                  :title="t('local_data_sort_title')"
                >
                  <option value="">{{ t('local_data_sort_placeholder') }}</option>
                  <option v-for="f in ldSortFields" :key="f" :value="f">{{ ldSortFieldLabel(f) }}</option>
                </select>
                <button
                  class="icon-btn ld-sort-dir-btn"
                  type="button"
                  :disabled="!ldSortField"
                  @click="ldSortAsc = !ldSortAsc"
                  :title="ldSortAsc ? t('local_data_sort_asc') : t('local_data_sort_desc')"
                >
                  <icon :name="ldSortAsc ? 'arrowUpDown' : 'arrowDownUp'" :size="14" />
                </button>
              </span>
            </div>
            <div v-if="ldFilterOpen" class="ld-filter-row">
              <input
                v-model="ldFilter"
                type="text"
                class="ld-filter-input"
                :placeholder="t('local_data_filter_placeholder')"
              />
              <button v-if="ldFilter" class="icon-btn" type="button" @click="ldFilter = ''" :title="t('search_cancel')">
                <icon name="x" :size="14" />
              </button>
            </div>
            <div class="search-body">
            <p v-if="ldSearchLoading" class="ld-search-status">{{ t('local_data_search_loading') }}</p>
            <p v-else-if="ldSearchError" class="ld-search-status error">{{ ldSearchError }}</p>
            <p v-else-if="!ldAnyResults" class="ld-search-status">{{ t('local_data_search_no_results') }}</p>
            <p v-else-if="!ldActiveResults.length" class="ld-search-status">{{ t('local_data_source_no_results') }}</p>
            <p v-else-if="!ldFilteredResults.length" class="ld-search-status">{{ t('local_data_filter_no_results') }}</p>
            <ul v-else class="ld-result-list">
              <li v-for="r in ldSortedResults" :key="r.id" class="ld-result-item">
                <div class="ld-result-title">
                  <template v-if="r.qid">
                    <a :href="'https://database.factgrid.de/entity/' + r.qid" target="_blank" rel="noopener noreferrer" class="ld-result-label-link">
                      <span class="ld-result-label">{{ r.label }}</span>
                    </a>
                    <button class="icon-btn result-copy-btn" type="button"
                            @click="copyToClipboard('ld-label-' + r.id, r.label || r.qid)"
                            :title="t('result_copy_label')">
                      <icon :name="copiedKey === 'ld-label-' + r.id ? 'check' : 'copy'" :size="13" />
                    </button>
                    <span class="ld-result-id" @dblclick="copyToClipboard('ld-qid-' + r.id, r.qid)"
                          :title="t('result_copy_id_hint')">({{ r.qid }})</span>
                  </template>
                  <template v-else>
                    <a href="#" class="ld-result-label-link ld-result-no-qid" @click.prevent="toggleLdDetails(r)"
                       :title="ldExpandedId === r.id ? t('local_data_collapse') : t('local_data_expand')">
                      <span class="ld-result-label">{{ r.label }}</span>
                    </a>
                    <button class="icon-btn result-copy-btn" type="button"
                            @click="copyToClipboard('ld-label-' + r.id, r.label || r.id)"
                            :title="t('result_copy_label')">
                      <icon :name="copiedKey === 'ld-label-' + r.id ? 'check' : 'copy'" :size="13" />
                    </button>
                    <span class="ld-result-id" @dblclick="copyToClipboard('ld-id-' + r.id, r.id)"
                          :title="t('result_copy_id_hint')">({{ r.id }})</span>
                  </template>
                  <button
                    class="icon-btn ld-edit-btn"
                    type="button"
                    @click="startEditLd(r)"
                    :title="t('local_data_edit_button')"
                  >
                    <icon name="pencil" :size="13" />
                  </button>
                </div>
                <div class="ld-result-actions">
                  <button v-if="r.qid" class="secondary outline ld-load-btn"
                          :disabled="!selectedEntity || ldLoadingId !== null || loadLoading"
                          @click="loadLd(r)">
                    {{ ldLoadingId === r.id ? t("factgrid_loading_item") : t("entity_load_button") }}
                  </button>
                  <template v-else>
                    <button class="secondary outline ld-search-btn"
                            @click="searchLdAgain(r)">
                      {{ t("entity_search_external") }}
                    </button>
                    <button class="secondary outline ld-new-btn"
                            :disabled="!selectedEntity"
                            @click="startNewFromLd(r)">
                      {{ t("entity_new_button") }}
                    </button>
                  </template>
                </div>
                <div class="ld-result-desc-row">
                  <span v-if="r.description" class="ld-result-desc">{{ r.description }}</span>
                  <button
                    class="icon-btn ld-details-toggle"
                    type="button"
                    @click="toggleLdDetails(r)"
                    :title="ldExpandedId === r.id ? t('local_data_collapse') : t('local_data_expand')"
                  >
                    <icon name="chevron" :size="14" :class="{ 'chevron-up': ldExpandedId === r.id }" />
                  </button>
                </div>
                <div v-if="ldExpandedId === r.id" class="ld-result-details">
                  <dl class="ld-result-details-fields">
                    <template v-for="(v, k) in r.fields" :key="k">
                      <dt>{{ k }}</dt>
                      <dd>
                        <a v-if="isHttpUrl(v)" :href="v" target="_blank" rel="noopener noreferrer">{{ v }}</a>
                        <template v-else>{{ v }}</template>
                      </dd>
                    </template>
                  </dl>
                </div>
              </li>
            </ul>
            <div v-if="ldActiveResults.length" class="ld-search-footer">
              <span class="ld-search-count">{{ t('local_data_search_count', { shown: ldFilteredResults.length, total: ldTotalHits[ldActiveTab] ?? 0 }) }}</span>
            </div>
            </div>
          </div>
          <div v-if="!searchCollapsed.ld && !ldShowAll" class="search-resize-handle" :class="{ dragging: resizingSearch === 'ld' }" @mousedown="startSearchResize($event, 'ld')"></div>
          </div>

          <template v-if="selectedEntity && (isNew || loadedData) && !fgSearchActive && !wdSearchActive && !gndSearchActive && !ldSearchActive">
            <h3>{{ isNew ? t('entity_new_heading', { name: getEntityLabel(selectedEntity) }) : t('entity_loaded_heading', { name: getEntityLabel(selectedEntity), qid: loadedQid }) }}</h3>

            <div v-if="simpleFields.length" class="card">
              <div class="fields-grid">
                <div v-for="f in simpleFields" :key="f.name" class="field-row">
                  <label>
                    {{ f.label }}<span v-if="f.required" class="field-required">*</span>
                  </label>
                  <field-input v-if="!f.supports_references"
                               :field="f"
                               v-model="pendingData[f.name]" />
                  <field-input v-else
                               :field="f"
                               v-model="pendingData[f.name]"
                               v-model:sources="pendingData[f.name + '_sources']" />
                </div>
              </div>
            </div>

            <section v-for="f in statementFields" :key="f.name" class="card statement-section">
              <statement-list-editor
                :field="f"
                :parent-qid="loadedQid"
                :clear-signal="clearSignal"
                @update:pending="(name, ops, fc) => onPendingChange(name, ops, fc)"
              />
            </section>
          </template>

          <p v-else-if="selectedEntity && !isNew && !loadedData" class="entity-empty">
            {{ t('entity_empty_hint') }}
          </p>
        </section>
      </main>

      <commit-dialog
        :open="commitOpen"
        :pending-data="pendingData"
        :loaded-data="loadedData"
        :is-new="isNew"
        :entity-config="selectedEntity ?? {}"
        :pending-statements="pendingStatements"
        @close="commitOpen = false"
        @saved="onSaved"
      />

      <local-data-info-modal
        :open="ldInfoOpen"
        :entry="ldInfoEntry"
        @close="ldInfoOpen = false"
      />

      <local-data-edit-modal
        :open="ldEditOpen"
        :entry="ldEditEntry"
        :saving="ldEditSaving"
        :error="ldEditError"
        @close="ldEditOpen = false"
        @save="saveLdEdit"
      />
    </div>
  `,
};
