import { useI18n } from "../i18n.js";
import DateTimeInput from "./DateTimeInput.js";
import ItemSearchInput from "./ItemSearchInput.js";
import SourceBlockEditor from "./SourceBlockEditor.js";

export default {
  name: "FieldInput",
  components: { DateTimeInput, ItemSearchInput, SourceBlockEditor },
  props: {
    field: { type: Object, required: true },
    modelValue: { default: null },
    // Single-valued field: list[block]. Multivalued field: list[list[block]] (positional with modelValue).
    sources: { default: null },
  },
  emits: ["update:modelValue", "update:sources"],
  setup(props, { emit }) {
    const { computed, watch, onMounted } = Vue;
    const { t } = useI18n();

    // Log field props to check for default_value (especially for instance_of and station_id)
    if (props.field.name === "instance_of" || props.field.name === "station_id") {
      console.log("FieldInput setup - field:", props.field.name, "modelValue:", props.modelValue);
    }
    
    onMounted(() => {
      // Log when the component is mounted to verify it has the correct value
      if (props.field.name === "station_id") {
        console.log("FieldInput mounted - station_id, modelValue:", props.modelValue);
      }
    });
    
    const isItem = computed(
      () => props.field.wikibase_type === "wikibase-item",
    );
    const isNumber = computed(() => props.field.wikibase_type === "quantity");
    const isUrl = computed(() => props.field.wikibase_type === "url");
    const isTime = computed(() => props.field.wikibase_type === "time");
    const isSitelink = computed(
      () =>
        props.field.field_type === "sitelink" ||
        props.field.wikibase_type === "sitelink",
    );
    const isList = computed(
      () => props.field.field_type === "list" || isSitelink.value,
    );
    const supportsRefs = computed(() => !!props.field.supports_references);

    // Allowed target wikis from the schema annotation (e.g. ["dewiki", "wikidatawiki"]).
    // Sites of already-loaded sitelinks are kept as options even when not listed in
    // allowed_sites, so existing values render correctly and are preserved on save
    // (the delta sync must see them, otherwise they would be removed).
    const siteOptions = computed(() => {
      const sites = props.field.allowed_sites;
      const base = Array.isArray(sites) && sites.length ? [...sites] : [];
      const vals = Array.isArray(props.modelValue) ? props.modelValue : [];
      for (const v of vals) {
        if (v && typeof v === "object" && v.site && !base.includes(v.site))
          base.push(v.site);
      }
      return base.length ? base : null;
    });

    const inputType = computed(() => {
      if (isNumber.value) return "number";
      if (isUrl.value) return "url";
      return "text";
    });

    const emptySitelink = () => ({ site: "", title: "" });

    const listVal = computed(() => {
      if (!isList.value) return [];
      const empty = isSitelink.value ? emptySitelink() : "";
      if (Array.isArray(props.modelValue))
        return props.modelValue.length ? props.modelValue : [empty];
      return props.modelValue ? [props.modelValue] : [empty];
    });

    const singleSources = computed(() =>
      Array.isArray(props.sources) ? props.sources : [],
    );

    function updateList(idx, newVal) {
      const arr = [...listVal.value];
      arr[idx] = newVal;
      emit("update:modelValue", arr);
    }

    function updateSitelink(idx, key, val) {
      const arr = [...listVal.value];
      const cur =
        arr[idx] && typeof arr[idx] === "object" ? { ...arr[idx] } : emptySitelink();
      cur[key] = val;
      arr[idx] = cur;
      emit("update:modelValue", arr);
    }

    function updateSingleSitelink(key, val) {
      const cur =
        props.modelValue && typeof props.modelValue === "object"
          ? { ...props.modelValue }
          : emptySitelink();
      cur[key] = val;
      emit("update:modelValue", cur);
    }

    function addListItem() {
      emit("update:modelValue", [
        ...listVal.value,
        isSitelink.value ? emptySitelink() : "",
      ]);
      if (supportsRefs.value) {
        const next = Array.isArray(props.sources) ? [...props.sources] : [];
        next.push([]);
        emit("update:sources", next);
      }
    }

    function removeListItem(idx) {
      const arr = listVal.value.filter((_, i) => i !== idx);
      emit("update:modelValue", arr.length ? arr : [""]);
      if (supportsRefs.value) {
        const next = Array.isArray(props.sources) ? [...props.sources] : [];
        next.splice(idx, 1);
        emit("update:sources", next);
      }
    }

    function sourcesForIndex(idx) {
      if (!Array.isArray(props.sources)) return [];
      return Array.isArray(props.sources[idx]) ? props.sources[idx] : [];
    }

    function updateSourcesForIndex(idx, blocks) {
      const next = Array.isArray(props.sources) ? [...props.sources] : [];
      while (next.length <= idx) next.push([]);
      next[idx] = blocks;
      emit("update:sources", next);
    }

    function onSingle(e) {
      const v = e.target ? e.target.value : e;
      emit(
        "update:modelValue",
        isNumber.value ? (v === "" ? null : Number(v)) : v,
      );
    }

    return {
      isItem,
      isNumber,
      isUrl,
      isTime,
      isSitelink,
      isList,
      siteOptions,
      inputType,
      listVal,
      supportsRefs,
      singleSources,
      updateList,
      updateSitelink,
      updateSingleSitelink,
      addListItem,
      removeListItem,
      sourcesForIndex,
      updateSourcesForIndex,
      onSingle,
      t,
    };
  },
  template: `
    <div>
      <!-- List field -->
      <template v-if="isList">
        <div v-for="(val, idx) in listVal" :key="idx" class="list-field-item-group">
          <div class="list-field-item">
            <template v-if="isSitelink">
              <select
                v-if="siteOptions"
                class="sitelink-site"
                :value="val?.site ?? ''"
                @change="updateSitelink(idx, 'site', $event.target.value)"
              >
                <option value="" disabled>{{ t('sitelink_select_site') }}</option>
                <option v-for="s in siteOptions" :key="s" :value="s">{{ s }}</option>
              </select>
              <input
                v-else
                type="text"
                :value="val?.site ?? ''"
                :placeholder="t('sitelink_site_placeholder')"
                @input="updateSitelink(idx, 'site', $event.target.value)"
              />
              <input
                type="text"
                :value="val?.title ?? ''"
                :placeholder="t('sitelink_title_placeholder')"
                @input="updateSitelink(idx, 'title', $event.target.value)"
              />
            </template>
            <item-search-input
              v-else-if="isItem"
              :model-value="val"
              @update:model-value="updateList(idx, $event)"
            />
            <date-time-input
              v-else-if="isTime"
              :model-value="val || ''"
              @update:model-value="updateList(idx, $event)"
            />
            <input
              v-else
              :type="inputType"
              :value="val"
              @input="updateList(idx, $event.target.value)"
            />
            <button class="icon-btn danger" type="button" :title="t('stmt_remove_button')"
                    @click.prevent="removeListItem(idx)">
              <icon name="x" />
            </button>
          </div>
          <source-block-editor v-if="supportsRefs"
                               :reference-fields="field.reference_fields"
                               :model-value="sourcesForIndex(idx)"
                               @update:model-value="updateSourcesForIndex(idx, $event)" />
        </div>
        <button class="link-btn" type="button" @click.prevent="addListItem">
          <icon name="plus" /> {{ t('field_add_item') }}
        </button>
      </template>

      <!-- Single item field -->
      <template v-else>
        <template v-if="isSitelink">
          <select
            v-if="siteOptions"
            class="sitelink-site"
            :value="modelValue?.site ?? ''"
            @change="updateSingleSitelink('site', $event.target.value)"
          >
            <option value="" disabled>{{ t('sitelink_select_site') }}</option>
            <option v-for="s in siteOptions" :key="s" :value="s">{{ s }}</option>
          </select>
          <input
            v-else
            type="text"
            :value="modelValue?.site ?? ''"
            :placeholder="t('sitelink_site_placeholder')"
            @input="updateSingleSitelink('site', $event.target.value)"
          />
          <input
            type="text"
            :value="modelValue?.title ?? ''"
            :placeholder="t('sitelink_title_placeholder')"
            @input="updateSingleSitelink('title', $event.target.value)"
          />
        </template>
        <item-search-input
          v-else-if="isItem"
          :model-value="modelValue || ''"
          @update:model-value="$emit('update:modelValue', $event)"
        />
        <date-time-input
          v-else-if="isTime"
          :model-value="modelValue || ''"
          @update:model-value="$emit('update:modelValue', $event)"
        />
        <input
          v-else
          :type="inputType"
          :value="modelValue ?? ''"
          @input="onSingle"
        />
        <source-block-editor v-if="supportsRefs"
                             :reference-fields="field.reference_fields"
                             :model-value="singleSources"
                             @update:model-value="$emit('update:sources', $event)" />
      </template>
    </div>
  `,
};
