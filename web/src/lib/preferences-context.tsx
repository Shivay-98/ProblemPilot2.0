'use client';

import React, { createContext, useContext, useEffect, useState, useCallback } from 'react';

interface PreferencesContextType {
  voiceEnabled: boolean;
  toggleVoice: () => void;
  speak: (text: string) => void;
  theme: 'dark' | 'light';
  toggleTheme: () => void;
}

const PreferencesContext = createContext<PreferencesContextType>({
  voiceEnabled: false,
  toggleVoice: () => {},
  speak: () => {},
  theme: 'dark',
  toggleTheme: () => {},
});

export const PreferencesProvider: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const [voiceEnabled, setVoiceEnabled] = useState(false);
  const [theme, setTheme] = useState<'dark' | 'light'>('dark');

  // Initialize from localStorage on mount
  useEffect(() => {
    if (typeof window === 'undefined') return;
    const savedVoice = localStorage.getItem('problempilot_voice') === 'true';
    setVoiceEnabled(savedVoice);

    const savedTheme = (localStorage.getItem('problempilot_theme') as 'dark' | 'light') || 'dark';
    setTheme(savedTheme);
    if (savedTheme === 'dark') {
      document.documentElement.classList.add('dark');
    } else {
      document.documentElement.classList.remove('dark');
    }
  }, []);

  const speak = useCallback(
    (text: string) => {
      if (!voiceEnabled || !text || typeof window === 'undefined' || !('speechSynthesis' in window)) {
        return;
      }
      try {
        window.speechSynthesis.cancel();
        const cleanText = text.replace(/[*_#`\[\]()<>]/g, ' ').slice(0, 300);
        const utterance = new SpeechSynthesisUtterance(cleanText);
        utterance.rate = 1.0;
        utterance.pitch = 1.0;
        window.speechSynthesis.speak(utterance);
      } catch (err) {
        console.debug('TTS voice error:', err);
      }
    },
    [voiceEnabled]
  );

  const toggleVoice = () => {
    setVoiceEnabled((prev) => {
      const next = !prev;
      localStorage.setItem('problempilot_voice', String(next));
      if (next && typeof window !== 'undefined' && 'speechSynthesis' in window) {
        window.speechSynthesis.cancel();
        const u = new SpeechSynthesisUtterance('Voice narration enabled.');
        window.speechSynthesis.speak(u);
      } else if (!next && typeof window !== 'undefined' && 'speechSynthesis' in window) {
        window.speechSynthesis.cancel();
      }
      return next;
    });
  };

  const toggleTheme = () => {
    setTheme((prev) => {
      const next = prev === 'dark' ? 'light' : 'dark';
      localStorage.setItem('problempilot_theme', next);
      if (next === 'dark') {
        document.documentElement.classList.add('dark');
      } else {
        document.documentElement.classList.remove('dark');
      }
      return next;
    });
  };

  return (
    <PreferencesContext.Provider
      value={{
        voiceEnabled,
        toggleVoice,
        speak,
        theme,
        toggleTheme,
      }}
    >
      {children}
    </PreferencesContext.Provider>
  );
};

export const usePreferences = () => useContext(PreferencesContext);
