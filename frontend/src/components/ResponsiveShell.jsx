import { useEffect, useRef, useState } from 'react';
import { ActionIcon, AppShell, Box, Text } from '@mantine/core';
import { useMediaQuery } from '@mantine/hooks';
import { Menu } from 'lucide-react';
import { useLocation } from 'react-router-dom';
import useBrowserStorage from '../hooks/useBrowserStorage';
import Sidebar from './Sidebar';
import logo from '../images/logo.png';

/** Viewport presentation never writes the saved desktop navigation intent. */
export default function ResponsiveShell({ authenticated, children }) {
  const [desktopOpen, setDesktopOpen] = useBrowserStorage(
    'dispatcharr_sidebar_open',
    true
  );
  const narrow = useMediaQuery('(max-width: 48em)', undefined, {
    getInitialValueInEffect: false,
  });
  const [mobileOpen, setMobileOpen] = useState(false);
  const triggerRef = useRef(null);
  const location = useLocation();

  useEffect(() => {
    setMobileOpen(false);
  }, [location.key, narrow]);

  const closeMobile = () => {
    setMobileOpen(false);
    requestAnimationFrame(() => triggerRef.current?.focus());
  };

  return (
    <AppShell
      className="responsive-shell"
      data-narrow={narrow || undefined}
      header={{ height: 0 }}
      navbar={{
        width: authenticated && !narrow ? (desktopOpen ? 220 : 60) : 0,
        breakpoint: 0,
      }}
    >
      {authenticated && narrow && (
        <Box className="mobile-navigation-bar">
          <ActionIcon
            ref={triggerRef}
            size={44}
            variant="subtle"
            color="gray"
            aria-label="Open navigation"
            aria-controls="application-navigation"
            aria-expanded={mobileOpen}
            onClick={() => setMobileOpen(true)}
          >
            <Menu size={22} />
          </ActionIcon>
          <img src={logo} width={26} height={26} alt="" />
          <Text>Dispatcharr</Text>
        </Box>
      )}
      {authenticated && narrow && (
        <div
          className="navigation-backdrop"
          data-open={mobileOpen || undefined}
          onClick={closeMobile}
          aria-hidden="true"
        />
      )}
      {authenticated && (
        <Sidebar
          drawerWidth={220}
          miniDrawerWidth={60}
          collapsed={!narrow && !desktopOpen}
          mobile={narrow}
          mobileOpen={mobileOpen}
          onNavigate={narrow ? closeMobile : undefined}
          toggleDrawer={
            narrow ? closeMobile : () => setDesktopOpen((open) => !open)
          }
        />
      )}
      <AppShell.Main
        className="application-main"
        inert={narrow && mobileOpen ? true : undefined}
      >
        <Box
          className="application-content"
          style={{
            '--app-mobile-offset':
              authenticated && narrow
                ? 'calc(44px + env(safe-area-inset-top, 0px))'
                : '0px',
          }}
        >
          {children}
        </Box>
      </AppShell.Main>
    </AppShell>
  );
}
