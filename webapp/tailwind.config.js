/** Build-time Tailwind: replaces the 400 KB cdn.tailwindcss.com runtime. */
module.exports = {
  content: [
    "./templates/**/*.html",
    "./static/js/**/*.js",
    "./*.py",
    "./routers/**/*.py",
    "./services/**/*.py",
  ],
  theme: {
    extend: {
      fontFamily: {
        sans: ["ui-sans-serif", "system-ui", "Roboto", "Segoe UI", "Noto Sans Devanagari", "sans-serif"],
        display: ["Playfair Display", "Georgia", "serif"],
      },
    },
  },
};
