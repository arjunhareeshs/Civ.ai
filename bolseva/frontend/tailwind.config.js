/** @type {import('tailwindcss').Config} */
export default {
  content: [
    "./index.html",
    "./src/**/*.{js,ts,jsx,tsx}",
  ],
  theme: {
    extend: {
      colors: {
        'sandal-bg': '#F6F0E6',
        'cream-card': '#FFFDF9',
        'primary-red': '#C85C5C',
        'primary-red-hover': '#B54D4D',
        'primary-red-light': '#FDF3F3',
        'charcoal': '#2E2926',
        'warm-gray': '#756E68',
        'sand-border': '#E8DDD0',
        'calm-green': '#4F8B70',
        'calm-green-light': '#F2F8F5',
        'soft-amber': '#C68A38',
        'soft-amber-light': '#FDF8F0',
        'subtle-sandal': '#EFE6D8',
      },
      fontFamily: {
        sans: ['"Plus Jakarta Sans"', '"Noto Sans Tamil"', 'system-ui', '-apple-system', 'sans-serif'],
        tamil: ['"Noto Sans Tamil"', 'sans-serif'],
      },
      fontSize: {
        base: ['18px', '1.6'],
        lg: ['20px', '1.5'],
        xl: ['22px', '1.4'],
        '2xl': ['26px', '1.35'],
        '3xl': ['32px', '1.25'],
      },
      borderRadius: {
        'card': '14px',
        'pill': '9999px',
      },
      boxShadow: {
        'subtle': '0 2px 8px -2px rgba(46, 41, 38, 0.05), 0 1px 3px 0 rgba(46, 41, 38, 0.03)',
        'elevated': '0 8px 24px -4px rgba(46, 41, 38, 0.07), 0 3px 6px -2px rgba(46, 41, 38, 0.04)',
        'orb': '0 8px 18px -10px rgba(46, 41, 38, 0.28)',
      },
      animation: {
        'pulse-subtle': 'pulseSubtle 2.5s ease-in-out infinite',
      },
      keyframes: {
        pulseSubtle: {
          '0%, 100%': { transform: 'scale(1)' },
          '50%': { transform: 'scale(1.03)' },
        },
        float: {
          '0%, 100%': { transform: 'translateY(0px)' },
          '50%': { transform: 'translateY(-6px)' },
        },
      },
    },
  },
  plugins: [],
}
