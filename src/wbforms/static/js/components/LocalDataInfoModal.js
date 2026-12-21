import { isHttpUrl } from "../util.js";
import { useI18n } from "../i18n.js";

// Draggable, resizable, non-blocking info panel that keeps one local data
// XLS row visible while the editor works on the form. Drag it by the header,
// resize it by the bottom-left or bottom-right corner handle. Position and
// size are remembered for the session and clamped so the modal always stays
// fully on screen; it does not block interaction with the form behind it.
export default {
  name: "LocalDataInfoModal",
  props: {
    open: { type: Boolean, default: false },
    entry: { type: Object, default: null },
  },
  emits: ["close"],
  setup(props) {
    const { ref, computed, watch, onMounted, onBeforeUnmount } = Vue;
    const { t } = useI18n();

    // null = not placed yet (the first open picks the default top-right spot).
    const pos = ref({ x: null, y: null });
    const copiedKey = ref("");
    const collapsed = ref(false);
    // null = CSS default (420px wide, max-height 70vh); explicit px once the
    // user resizes the modal by a corner handle. Remembered for the session.
    const size = ref({ w: null, h: null });
    const modalEl = ref(null);
    let dragOffset = null;
    let resizeStart = null;
    let copiedTimer = null;

    const MIN_W = 280;
    const MIN_H = 120;
    const MARGIN = 8;

    function clamp(v, lo, hi) {
      return Math.min(Math.max(v, lo), Math.max(lo, hi));
    }

    // Effective rendered size: explicit px after a manual resize, otherwise
    // the actual DOM size (CSS defaults) while open, else the CSS defaults.
    function effectiveSize() {
      return {
        w: size.value.w ?? modalEl.value?.offsetWidth ?? 420,
        h: size.value.h ?? modalEl.value?.offsetHeight ?? window.innerHeight * 0.7,
      };
    }

    // Place the modal fully on screen: default top-right on the first open,
    // afterwards the remembered position clamped to the viewport (so a mode
    // resized earlier can never reopen hanging off-screen).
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

    // Reset to expanded every time the modal opens; (re-)place it on screen.
    watch(
      () => props.open,
      (isOpen) => {
        if (isOpen) {
          collapsed.value = false;
          ensurePlacement();
        }
      },
    );

    // Keep the modal on screen when the viewport changes while it is open.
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

    // --- Resize via the bottom corner handles ---
    // "se": bottom-right corner — left/top edges stay fixed.
    // "sw": bottom-left corner — right/top edges stay fixed, x moves with w.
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
      // Corner handles (se/sw) change width and height, side handles (e/w)
      // only the width.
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

    // Copy a cell value to the clipboard; shows a check icon as feedback.
    // Falls back to execCommand when the async clipboard API is unavailable
    // (non-secure context, e.g. plain http on a LAN host).
    async function copyValue(key, value) {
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

    onBeforeUnmount(() => {
      stopDrag();
      stopResize();
      clearTimeout(copiedTimer);
    });

    // Non-empty cells of the XLS row, in column order.
    const fields = computed(() => props.entry?.fields ?? {});

    return {
      modalEl,
      modalStyle,
      startDrag,
      startResizeSE,
      startResizeSW,
      startResizeE,
      startResizeW,
      copyValue,
      copiedKey,
      collapsed,
      fields,
      isHttpUrl,
      t,
    };
  },
  template: `
    <div v-if="open && entry" ref="modalEl" class="ld-info-modal" :style="modalStyle">
      <div class="ld-info-modal-header" @mousedown.prevent="startDrag" :title="t('local_data_info_drag_hint')">
        <strong>
          {{ entry.label }}
          <span class="ld-info-modal-id">({{ entry.id }})</span>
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
        <dl class="ld-info-modal-fields">
          <template v-for="(v, k) in fields" :key="k">
            <dt>{{ k }}</dt>
            <dd>
              <a v-if="isHttpUrl(v)" class="ld-info-value" :href="v" target="_blank" rel="noopener noreferrer">{{ v }}</a>
              <span v-else class="ld-info-value">{{ v }}</span>
              <button
                class="icon-btn ld-copy-btn"
                type="button"
                @click="copyValue(k, v)"
                :title="copiedKey === k ? t('local_data_copied') : t('local_data_copy')"
              >
                <icon :name="copiedKey === k ? 'check' : 'copy'" :size="13" />
              </button>
            </dd>
          </template>
        </dl>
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
