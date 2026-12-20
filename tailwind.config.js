/** Tailwind build for Quizzical Beats (replaces the CDN play script).
 *
 * Build: scripts/build-css.sh (the Docker image runs the same build).
 * Colours: one look with KaufDeinQuiz and LeagueLedger (docs/ux-principles.md,
 * values from quizarium/design-tokens). The class names stay (navy = brand,
 * orange = main action, teal = links and info) so every template keeps working.
 */
module.exports = {
  content: [
    './musicround/templates/**/*.html',
    './musicround/**/*.py',
  ],
  theme: {
    extend: {
      colors: {
        navy: {
          50: '#eef3f0',
          100: '#d9e4de',
          200: '#b3c9bd',
          300: '#8cae9d',
          400: '#5f8c77',
          500: '#3d6f59',
          600: '#1f5443',
          700: '#18483a',
          800: '#123c30', // Tannengruen (brand, header, headings)
          900: '#0b2a21',
        },
        teal: {
          50: '#eaf5f9',
          100: '#d2eaf3',
          200: '#a9d6e7',
          300: '#74bcd6',
          500: '#007caa', // Info blue (links, secondary actions)
          600: '#006a92',
          700: '#005a7c',
          800: '#004a66',
          900: '#003a50',
        },
        orange: {
          50: '#fdf6e7', // yellow tints: highlight for "this is next"
          100: '#fbecc8',
          200: '#f8dc9c',
          300: '#f5c067', // Gelb (accent, used sparingly)
          500: '#123c30', // main action = Tannengruen, filled
          600: '#0b2a21',
          700: '#9c3d2b', // Rostrot (second accent, warning text)
          800: '#8a3925',
          900: '#6e2c1c',
        },
        gray: {
          100: '#faf6e9', // Papier (page background)
          800: '#212121', // Dark Gray (text)
        },
      },
      fontFamily: {
        montserrat: ['"DM Serif Text"', 'Georgia', 'serif'], // headings
        opensans: ['"DM Sans"', 'system-ui', 'sans-serif'], // everything else
      },
    },
  },
  plugins: [],
};
