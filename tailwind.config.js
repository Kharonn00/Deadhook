/* Tailwind build settings.
   The build reads every template and keeps only the classes in use. */
module.exports = {
  darkMode: 'class',
  content: ['./app/templates/**/*.html', './app/static/js/**/*.js'],
  theme: { extend: { colors: { brand: { 50: '#eef2ff', 500: '#6366f1', 600: '#4f46e5', 700: '#4338ca' } }, fontFamily: { sans: ['Plus Jakarta Sans', 'ui-sans-serif', 'system-ui', 'sans-serif'], mono: ['JetBrains Mono', 'ui-monospace', 'SFMono-Regular', 'monospace'] } } },
};
