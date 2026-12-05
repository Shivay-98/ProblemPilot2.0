'use client';

import React, { createContext, useContext, useState, useEffect } from 'react';
import { User } from '@/types';
import { api } from '@/lib/api';

interface AuthContextType {
  user: User | null;
  operatingMode: 'autonomous' | 'guided' | 'hybrid';
  isLoading: boolean;
  isAuthModalOpen: boolean;
  authTab: 'login' | 'register';
  openAuthModal: (tab?: 'login' | 'register') => void;
  closeAuthModal: () => void;
  setAuthTab: (tab: 'login' | 'register') => void;
  login: (email: string, password: string) => Promise<void>;
  register: (name: string, username: string, email: string, password: string) => Promise<void>;
  logout: () => void;
  setOperatingMode: (mode: 'autonomous' | 'guided' | 'hybrid') => Promise<void>;
}

const AuthContext = createContext<AuthContextType | undefined>(undefined);

export function AuthProvider({ children }: { children: React.ReactNode }) {
  const [user, setUser] = useState<User | null>(null);
  const [operatingMode, setOperatingModeState] = useState<'autonomous' | 'guided' | 'hybrid'>('hybrid');
  const [isLoading, setIsLoading] = useState<boolean>(true);
  const [isAuthModalOpen, setIsAuthModalOpen] = useState<boolean>(false);
  const [authTab, setAuthTab] = useState<'login' | 'register'>('login');

  useEffect(() => {
    // Initialize operating mode from localStorage if available
    const savedMode = localStorage.getItem('p2p_operating_mode') as 'autonomous' | 'guided' | 'hybrid';
    if (savedMode && ['autonomous', 'guided', 'hybrid'].includes(savedMode)) {
      setOperatingModeState(savedMode);
    }

    async function checkAuth() {
      const token = api.getToken();
      if (!token) {
        setIsLoading(false);
        setIsAuthModalOpen(true);
        return;
      }

      try {
        const currentUser = await api.getMe();
        setUser(currentUser);
        if (currentUser.operating_mode) {
          setOperatingModeState(currentUser.operating_mode as any);
          localStorage.setItem('p2p_operating_mode', currentUser.operating_mode);
        }
        setIsAuthModalOpen(false);
      } catch (err) {
        console.warn('Session verification failed:', err);
        api.setToken(null);
        api.setUser(null);
        setUser(null);
        setIsAuthModalOpen(true);
      } finally {
        setIsLoading(false);
      }
    }

    checkAuth();

    const handleExpired = () => {
      setUser(null);
      setIsAuthModalOpen(true);
    };

    window.addEventListener('auth:expired', handleExpired);
    return () => window.removeEventListener('auth:expired', handleExpired);
  }, []);

  const openAuthModal = (tab: 'login' | 'register' = 'login') => {
    setAuthTab(tab);
    setIsAuthModalOpen(true);
  };

  const closeAuthModal = () => {
    if (user) {
      setIsAuthModalOpen(false);
    }
  };

  const login = async (email: string, password: string) => {
    const res = await api.login(email, password);
    setUser(res.user);
    setIsAuthModalOpen(false);
  };

  const register = async (name: string, username: string, email: string, password: string) => {
    const res = await api.register(name, username, email, password);
    setUser(res.user);
    setIsAuthModalOpen(false);
  };

  const logout = () => {
    void api.logout();
    api.setToken(null);
    api.setUser(null);
    setUser(null);
    setIsAuthModalOpen(true);
  };

  const setOperatingMode = async (mode: 'autonomous' | 'guided' | 'hybrid') => {
    setOperatingModeState(mode);
    try {
      localStorage.setItem('p2p_operating_mode', mode);
    } catch (e) {
      // ignore localStorage quota error
    }

    if (user) {
      try {
        await api.updateSettings({ operating_mode: mode });
        const updated = { ...user, operating_mode: mode };
        setUser(updated);
        api.setUser(updated);
      } catch (err) {
        console.error('Failed to change operating mode on server:', err);
      }
    }
  };

  return (
    <AuthContext.Provider
      value={{
        user,
        operatingMode,
        isLoading,
        isAuthModalOpen,
        authTab,
        openAuthModal,
        closeAuthModal,
        setAuthTab,
        login,
        register,
        logout,
        setOperatingMode,
      }}
    >
      {children}
    </AuthContext.Provider>
  );
}

export function useAuth() {
  const context = useContext(AuthContext);
  if (!context) {
    throw new Error('useAuth must be used within an AuthProvider');
  }
  return context;
}
