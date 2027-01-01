// Semantic roles reference the existing source palette, not a replacement skin.
export const uiTokens = {
  background: '#18181b',
  surface: '#27272a',
  header: '#3e3e45',
  border: '#444',
  text: '#ffffff',
  secondaryText: '#d4d4d8',
  navigation: '#1a1a1e',
  navigationBorder: '#2a2a2e',
  activeNavigation: '#245043',
  activeNavigationBorder: '#3ba882',
  focus: 'var(--mantine-primary-color-filled)',
};

export const uiLayers = {
  tableHeader: 10,
  navigation: 100,
  fixedPanel: 80,
  player: 150,
  modal: 200,
  confirmation: 1000,
  menu: 1100,
  tooltip: 1200,
  feedback: 1300,
};

export const uiCSSVariables = () => ({
  variables: Object.fromEntries(Object.entries(uiTokens).map(([role, value]) => [
    `--ui-${role.replace(/[A-Z]/g, (letter) => `-${letter.toLowerCase()}`)}`, value,
  ])),
  light: {},
  dark: {},
});
