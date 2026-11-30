(() => {
  const themeKey = 'fulfillment-theme-accent';
  const densityKey = 'fulfillment-interface-density';
  const themes = new Set(['moss', 'fog', 'iris', 'gray', 'purple', 'pink']);
  const densities = new Set(['100', '90', '82']);
  const root = document.documentElement;
  const url = new URL(window.location.href);
  const requested = url.searchParams.get('theme');
  const stored = key => {
    try { return localStorage.getItem(key); } catch { return null; }
  };
  const save = (key, value) => {
    try { localStorage.setItem(key, value); } catch {}
  };
  const savedTheme = stored(themeKey);
  const savedDensity = stored(densityKey);
  root.dataset.accent = themes.has(requested) ? requested : themes.has(savedTheme) ? savedTheme : 'moss';
  root.dataset.density = densities.has(savedDensity) ? savedDensity : '100';

  document.addEventListener('DOMContentLoaded', () => {
    const density = document.getElementById('interfaceDensity');
    if (density) {
      density.value = root.dataset.density;
      density.addEventListener('change', () => {
        const value = density.value;
        if (!densities.has(value) || value === root.dataset.density) return;
        root.dataset.density = value;
        save(densityKey, value);
        document.dispatchEvent(new Event('densitychange'));
      });
    }
    const picker = document.getElementById('themeAccent');
    if (!picker) return;
    picker.value = root.dataset.accent;
    picker.addEventListener('change', () => {
      const theme = picker.value;
      if (!themes.has(theme) || theme === root.dataset.accent) return;
      root.dataset.accent = theme;
      save(themeKey, theme);
      const current = new URL(window.location.href);
      if (current.searchParams.has('theme')) {
        current.searchParams.delete('theme');
        history.replaceState(history.state, '', current);
      }
      document.dispatchEvent(new Event('accentchange'));
    });
  });
})();
