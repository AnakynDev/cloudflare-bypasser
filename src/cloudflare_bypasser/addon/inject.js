// Cloudflare Turnstile attaches its widget with a closed shadow root, which
// makes it invisible to any JS-side DOM walk (element.shadowRoot === null).
// Forcing every attachShadow call open — before the page's own scripts run,
// in every frame — is what lets main.py's shadow-root search actually find
// the widget's iframe and checkbox.
(() => {
  if (window._shadowRootPatched) return;
  window._shadowRootPatched = true;

  const shadowRoots = new WeakMap();

  const originalAttachShadow = Element.prototype.attachShadow;
  Element.prototype.attachShadow = function (init) {
    const shadowRoot = originalAttachShadow.call(this, { ...init, mode: 'open' });
    shadowRoots.set(this, shadowRoot);
    return shadowRoot;
  };

  const descriptor = Object.getOwnPropertyDescriptor(Element.prototype, 'shadowRoot');
  if (descriptor && descriptor.get) {
    const originalGetter = descriptor.get;
    Object.defineProperty(Element.prototype, 'shadowRoot', {
      get: function () {
        return originalGetter.call(this) || shadowRoots.get(this);
      },
      configurable: true,
      enumerable: descriptor.enumerable,
    });
  }
})();
