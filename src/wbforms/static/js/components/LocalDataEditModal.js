import { useI18n } from "../i18n.js";

// Draggable, resizable, non-blocking edit panel for one local data row: same
// floating pattern as the info modal (drag by the header, resize by the
// bottom corners or the side edges, collapsible, clamped on screen), but
// every column is an input field. The parent loads the raw row
// (GET /api/local-data/row) into `entry.fields` and persists changes via
// `save` (PATCH /api/local-data/row).
export default {
  name: "LocalDataEditModal",
  props: {
    open: { type: Boolean, default: false },
    entry: { type: Object, default: null },
    saving: { type: Boolean, default: false },
    error: { type: String, default: "" },
  },
  emits: ["close", "save"],
  setup(props, { emit }) {
    const { ref, reactive, computed, watch, onMounted, onBeforeUnmount } = Vue;
    const { t } = useI18n();

    // null = not placed yet (the first open picks the default top-right spot).
    const pos = ref({ x: null, y: null });
    const collapsed = ref(false);
    // null = CSS default (480px wide, max-height 70vh); explicit px once the
    // user resizes the modal. Remembered for the session.
    const size = ref({ w: null, h: null });
    const modalEl = ref(null);
    const form = reactive({});
    let dragOffset = null;
    let resizeStart = null;

    const MIN_W = 320;
    const MIN_H = 120;
    const MARGIN = 8;

    function clamp(v, lo, hi) {
      return Math.min(Math.max(v, lo), Math.max(lo, hi));
    }

    // Effective rendered size: explicit px after a manual resize, otherwise
    // the actual DOM size (CSS defaults) while open, else the CSS defaults.
    function effectiveSize() {
      return {
        w: size.value.w ?? modalEl.value?.offsetWidth ?? 480,
        h: size.value.h ?? modalEl.value?.offsetHeight ?? window.innerHeight * 0.7,
      };
    }

    // Place the modal fully on screen: default top-right on the first open,
    // afterwards the remembered position clamped to the viewport.
    function ensurePlacement() {
      const { w, h } = effectiveSize();
      const maxX = Math.max(MARGIN, window.innerWidth - w - MARGIN);
      const maxY = Math.max(MARGIN, window.innerHeight - h - MARGIN);
      if (pos.value.x === null) {
        pos.value = {
          x: Math.max(MARGIN, window.innerWidth - w - 2 * MARGIN),
          y: Math.min(80, maxY),
        };
      } else {
        pos.value = {
          x: clamp(pos.value.x, MARGIN, maxX),
          y: clamp(pos.value.y, MARGIN, maxY),
        };
      }
    }

    // Reset the form from the entry every time the modal opens; (re-)place
    // the modal on screen.
    watch(
      () => props.open,
      (isOpen) => {
        if (isOpen) {
          collapsed.value = false;
          Object.keys(form).forEach((k) => {
            delete form[k];
          });
          Object.assign(form, props.entry?.fields ?? {});
          ensurePlacement();
        }
      },
    );

    function onWindowResize() {
      if (props.open) ensurePlacement();
    }
    onMounted(() => window.addEventListener("resize", onWindowResize));
    onBeforeUnmount(() => window.removeEventListener("resize", onWindowResize));

    // --- Move by dragging the header ---
    function startDrag(e) {
      dragOffset = { dx: e.clientX - pos.value.x, dy: e.clientY - pos.value.y };
      document.addEventListener("mousemove", onDrag);
      document.addEventListener("mouseup", stopDrag);
    }

    function onDrag(e) {
      if (!dragOffset) return;
      const { w, h } = effectiveSize();
      pos.value = {
        x: clamp(e.clientX - dragOffset.dx, MARGIN, window.innerWidth - w - MARGIN),
        y: clamp(e.clientY - dragOffset.dy, MARGIN, window.innerHeight - h - MARGIN),
      };
    }

    function stopDrag() {
      dragOffset = null;
      document.removeEventListener("mousemove", onDrag);
      document.removeEventListener("mouseup", stopDrag);
    }

    // --- Resize via the bottom corner handles and the side edges ---
    // "se": bottom-right corner — left/top edges stay fixed.
    // "sw": bottom-left corner — right/top edges stay fixed, x moves with w.
    // "e"/"w": side edges change only the width.
    function startResize(e, corner) {
      if (!modalEl.value) return;
      const { w, h } = effectiveSize();
      // Freeze the currently rendered size so the drag starts from what is
      // visible (before the first resize, width/height come from CSS).
      size.value = { w, h };
      resizeStart = {
        corner,
        px: e.clientX,
        py: e.clientY,
        x: pos.value.x,
        y: pos.value.y,
        w,
        h,
      };
      document.addEventListener("mousemove", onResize);
      document.addEventListener("mouseup", stopResize);
    }

    function startResizeSE(e) {
      startResize(e, "se");
    }

    function startResizeSW(e) {
      startResize(e, "sw");
    }

    function startResizeE(e) {
      startResize(e, "e");
    }

    function startResizeW(e) {
      startResize(e, "w");
    }

    function onResize(e) {
      if (!resizeStart) return;
      const dx = e.clientX - resizeStart.px;
      const dy = e.clientY - resizeStart.py;
      const h =
        resizeStart.corner === "e" || resizeStart.corner === "w"
          ? resizeStart.h
          : clamp(
              resizeStart.h + dy,
              MIN_H,
              window.innerHeight - resizeStart.y - MARGIN,
            );
      if (resizeStart.corner === "se" || resizeStart.corner === "e") {
        // Left edge stays fixed; the right edge moves with w.
        size.value = {
          w: clamp(resizeStart.w + dx, MIN_W, window.innerWidth - resizeStart.x - MARGIN),
          h,
        };
      } else {
        // Right edge stays fixed; the left edge (and thus x) moves with w.
        const rightEdge = resizeStart.x + resizeStart.w;
        const w = clamp(resizeStart.w - dx, MIN_W, rightEdge - MARGIN);
        size.value = { w, h };
        pos.value = { x: rightEdge - w, y: resizeStart.y };
      }
    }

    function stopResize() {
      resizeStart = null;
      document.removeEventListener("mousemove", onResize);
      document.removeEventListener("mouseup", stopResize);
    }

    onBeforeUnmount(() => {
      stopDrag();
      stopResize();
    });

    // Explicit height only while expanded — collapsed shows just the header.
    const modalStyle = computed(() => {
      const s = {
        left: (pos.value.x ?? MARGIN) + "px",
        top: (pos.value.y ?? 80) + "px",
      };
      if (size.value.w) s.width = size.value.w + "px";
      if (size.value.h && !collapsed.value) {
        s.height = size.value.h + "px";
        s.maxHeight = "none";
      }
      return s;
    });

    function submit() {
      if (!props.saving) emit("save", { ...form });
    }

    return {
      modalEl,
      modalStyle,
      startDrag,
      startResizeSE,
      startResizeSW,
      startResizeE,
      startResizeW,
      collapsed,
      form,
      submit,
      t,
    };
  },
  template: `
    <div v-if="open && entry" ref="modalEl" class="ld-info-modal ld-edit-modal" :style="modalStyle">
      <div class="ld-info-modal-header" @mousedown.prevent="startDrag" :title="t('local_data_info_drag_hint')">
        <strong>
          {{ t('local_data_edit_heading') }}
          <span class="ld-info-modal-id">({{ entry.row_key }})</span>
          <span v-if="entry.sourceLabel" class="ld-info-modal-source">{{ entry.sourceLabel }}</span>
        </strong>
        <span class="ld-info-modal-actions">
          <button
            class="icon-btn ld-collapse-btn"
            type="button"
            @mousedown.stop
            @click="collapsed = !collapsed"
            :title="collapsed ? t('local_data_expand') : t('local_data_collapse')"
          >
            <icon name="chevron" :size="14" :class="{ 'chevron-up': !collapsed }" />
          </button>
          <button class="icon-btn" type="button" @mousedown.stop @click="$emit('close')" :title="t('search_cancel')">
            <icon name="x" />
          </button>
        </span>
      </div>
      <div v-show="!collapsed" class="ld-info-modal-body">
        <p v-if="error" class="ld-search-status error">{{ error }}</p>
        <div class="ld-edit-form">
          <label v-for="(v, k) in form" :key="k" class="ld-edit-field">
            <span class="ld-edit-field-name">{{ k }}</span>
            <input v-model="form[k]" type="text" class="ld-edit-input" />
          </label>
        </div>
      </div>
      <div v-show="!collapsed" class="ld-edit-footer">
        <button class="secondary outline" type="button" :disabled="saving" @click="$emit('close')">
          {{ t('search_cancel') }}
        </button>
        <button type="button" :disabled="saving" @click="submit">
          {{ saving ? t('local_data_search_loading') : t('local_data_save_button') }}
        </button>
      </div>
      <div
        v-show="!collapsed"
        class="ld-resize-handle ld-resize-e"
        @mousedown.prevent.stop="startResizeE"
        :title="t('local_data_resize_hint')"
      ></div>
      <div
        v-show="!collapsed"
        class="ld-resize-handle ld-resize-w"
        @mousedown.prevent.stop="startResizeW"
        :title="t('local_data_resize_hint')"
      ></div>
      <div
        v-show="!collapsed"
        class="ld-resize-handle ld-resize-se"
        @mousedown.prevent.stop="startResizeSE"
        :title="t('local_data_resize_hint')"
      ></div>
      <div
        v-show="!collapsed"
        class="ld-resize-handle ld-resize-sw"
        @mousedown.prevent.stop="startResizeSW"
        :title="t('local_data_resize_hint')"
      ></div>
    </div>
  `,
};
