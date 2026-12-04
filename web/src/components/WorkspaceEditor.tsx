'use client';

import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { api } from '@/lib/api';
import { ProjectFile } from '@/types';
import {
  AlertCircle,
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  FileCode,
  FilePlus,
  Folder,
  FolderOpen,
  History,
  Pencil,
  RefreshCw,
  Replace,
  RotateCcw,
  Save,
  Search,
  Sparkles,
  Trash2,
  Upload,
  WrapText,
  X,
} from 'lucide-react';

interface WorkspaceEditorProps {
  projectId: string;
  projectName: string;
  initialFiles: ProjectFile[];
  isBuilding?: boolean;
  onBuildWithAI?: () => void;
  onWorkspaceMutated?: () => Promise<void> | void;
  onPreviewReloaded?: () => void;
}

interface TreeNode {
  name: string;
  path: string;
  isDir: boolean;
  file?: ProjectFile;
  children: TreeNode[];
}

function getStarterTemplate(filePath: string): string {
  const lower = filePath.toLowerCase();
  if (lower.endsWith('.py')) {
    return `"""${filePath}"""\n\n\ndef main() -> None:\n    pass\n`;
  }
  if (lower.endsWith('.html')) {
    return `<!DOCTYPE html>\n<html lang="en">\n<head>\n  <meta charset="UTF-8" />\n  <meta name="viewport" content="width=device-width, initial-scale=1.0" />\n  <title>Page</title>\n</head>\n<body>\n  <h1>Hello World</h1>\n</body>\n</html>\n`;
  }
  if (lower.endsWith('.css')) {
    return `/* ${filePath} */\n:root {\n  --accent: #6366f1;\n}\n`;
  }
  if (lower.endsWith('.json')) {
    return `{\n  \n}\n`;
  }
  if (lower.endsWith('.md')) {
    return `# ${filePath.split('/').pop()}\n\n`;
  }
  return '';
}

function getLanguageBadge(path: string, explicitLang?: string): string {
  if (explicitLang && explicitLang.trim()) return explicitLang.toUpperCase();
  const ext = path.split('.').pop()?.toLowerCase() || '';
  const map: Record<string, string> = {
    py: 'PYTHON',
    js: 'JS',
    jsx: 'JSX',
    ts: 'TS',
    tsx: 'TSX',
    html: 'HTML',
    css: 'CSS',
    json: 'JSON',
    md: 'MD',
    yml: 'YAML',
    yaml: 'YAML',
    sql: 'SQL',
    sh: 'SH',
  };
  return map[ext] || (ext ? ext.toUpperCase() : 'TEXT');
}

function buildFileTree(files: ProjectFile[]): TreeNode[] {
  const root: TreeNode[] = [];

  for (const file of files) {
    const parts = file.path.split('/').filter(Boolean);
    let currentLevel = root;
    let currentPath = '';

    parts.forEach((part, idx) => {
      currentPath = currentPath ? `${currentPath}/${part}` : part;
      const isLast = idx === parts.length - 1;
      let existing = currentLevel.find((n) => n.name === part && n.isDir === !isLast);
      if (!existing) {
        existing = {
          name: part,
          path: currentPath,
          isDir: !isLast,
          file: isLast ? file : undefined,
          children: [],
        };
        currentLevel.push(existing);
      }
      if (isLast) {
        existing.file = file;
      }
      currentLevel = existing.children;
    });
  }

  const sortNodes = (nodes: TreeNode[]): TreeNode[] =>
    nodes
      .sort((a, b) => {
        if (a.isDir !== b.isDir) return a.isDir ? -1 : 1;
        return a.name.localeCompare(b.name);
      })
      .map((n) => (n.isDir ? { ...n, children: sortNodes(n.children) } : n));

  return sortNodes(root);
}

export default function WorkspaceEditor({
  projectId,
  projectName,
  initialFiles,
  isBuilding = false,
  onBuildWithAI,
  onWorkspaceMutated,
  onPreviewReloaded,
}: WorkspaceEditorProps) {
  const [files, setFiles] = useState<ProjectFile[]>(initialFiles || []);
  const [openTabs, setOpenTabs] = useState<string[]>(() =>
    initialFiles && initialFiles.length > 0 ? [initialFiles[0].path] : []
  );
  const [activePath, setActivePath] = useState<string | null>(() =>
    initialFiles && initialFiles.length > 0 ? initialFiles[0].path : null
  );
  // Draft buffers per path for unsaved edits
  const [buffers, setBuffers] = useState<Record<string, string>>({});
  const [savedContents, setSavedContents] = useState<Record<string, string>>(() => {
    const map: Record<string, string> = {};
    (initialFiles || []).forEach((f) => {
      map[f.path] = f.content ?? '';
    });
    return map;
  });

  const [filterText, setFilterText] = useState('');
  const [expandedDirs, setExpandedDirs] = useState<Record<string, boolean>>({});
  const [isRefreshing, setIsRefreshing] = useState(false);
  const [isSaving, setIsSaving] = useState(false);
  const [isUploading, setIsUploading] = useState(false);
  const [isDragging, setIsDragging] = useState(false);
  const [wordWrap, setWordWrap] = useState(false);

  // Inline create / rename states
  const [showNewFileForm, setShowNewFileForm] = useState(false);
  const [newFilePath, setNewFilePath] = useState('');
  const [renamingPath, setRenamingPath] = useState<string | null>(null);
  const [renameTargetPath, setRenameTargetPath] = useState('');

  // Upload target directory
  const [uploadTargetDir, setUploadTargetDir] = useState('');
  const [overwriteOnUpload, setOverwriteOnUpload] = useState(true);

  // Find / Replace bar
  const [showFindBar, setShowFindBar] = useState(false);
  const [findQuery, setFindQuery] = useState('');
  const [replaceQuery, setReplaceQuery] = useState('');

  // History / Snapshots drawer
  const [showHistory, setShowHistory] = useState(false);
  const [snapshots, setSnapshots] = useState<any[]>([]);
  const [rollingBackVersion, setRollingBackVersion] = useState<number | null>(null);

  // Cursor & status feedback
  const [cursorPos, setCursorPos] = useState<{ line: number; col: number }>({ line: 1, col: 1 });
  const [feedback, setFeedback] = useState<{ type: 'success' | 'error' | 'info'; message: string } | null>(null);

  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const gutterRef = useRef<HTMLDivElement>(null);
  const uploadInputRef = useRef<HTMLInputElement>(null);
  const replaceSingleInputRef = useRef<HTMLInputElement>(null);

  const syncFromFileList = useCallback((nextList: ProjectFile[], preferredPath?: string | null) => {
    const sorted = [...nextList].sort((a, b) => a.path.localeCompare(b.path));
    setFiles(sorted);

    const nextSaved: Record<string, string> = {};
    sorted.forEach((f) => {
      nextSaved[f.path] = f.content ?? '';
    });
    setSavedContents(nextSaved);

    // Automatically expand parent folders
    const dirs: Record<string, boolean> = {};
    sorted.forEach((f) => {
      const parts = f.path.split('/');
      let cur = '';
      for (let i = 0; i < parts.length - 1; i++) {
        cur = cur ? `${cur}/${parts[i]}` : parts[i];
        dirs[cur] = true;
      }
    });
    setExpandedDirs((prev) => ({ ...dirs, ...prev }));

    setOpenTabs((prevTabs) => {
      const validSet = new Set(sorted.map((f) => f.path));
      const kept = prevTabs.filter((p) => validSet.has(p));
      if (preferredPath && validSet.has(preferredPath) && !kept.includes(preferredPath)) {
        kept.push(preferredPath);
      }
      if (kept.length === 0 && sorted.length > 0) {
        kept.push(sorted[0].path);
      }
      return kept;
    });

    setActivePath((prevActive) => {
      if (preferredPath && sorted.some((f) => f.path === preferredPath)) return preferredPath;
      if (prevActive && sorted.some((f) => f.path === prevActive)) return prevActive;
      return sorted[0]?.path || null;
    });
  }, []);

  const refreshWorkspaceFiles = useCallback(
    async (preferredPath?: string | null) => {
      setIsRefreshing(true);
      try {
        const res = await api.listWorkspaceFiles(projectId);
        syncFromFileList(res.files || [], preferredPath);
      } catch (err: any) {
        setFeedback({ type: 'error', message: err.message || 'Failed to load workspace files.' });
      } finally {
        setIsRefreshing(false);
      }
    },
    [projectId, syncFromFileList]
  );

  // Sync when parent passes updated initialFiles (e.g., after AI Build)
  useEffect(() => {
    if (initialFiles && initialFiles.length > 0) {
      syncFromFileList(initialFiles);
    } else {
      refreshWorkspaceFiles();
    }
  }, [projectId]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    if (initialFiles && initialFiles.length > 0 && files.length === 0) {
      syncFromFileList(initialFiles);
    }
  }, [initialFiles, files.length, syncFromFileList]);

  const loadSnapshots = useCallback(async () => {
    try {
      const res = await api.getProjectChangeHistory(projectId);
      setSnapshots(res.history || []);
    } catch {
      // ignore
    }
  }, [projectId]);

  useEffect(() => {
    if (showHistory) {
      loadSnapshots();
    }
  }, [showHistory, loadSnapshots]);

  const activeFile = useMemo(
    () => files.find((f) => f.path === activePath) || null,
    [files, activePath]
  );

  const activeContent = useMemo(() => {
    if (!activePath) return '';
    if (activePath in buffers) return buffers[activePath];
    return savedContents[activePath] ?? activeFile?.content ?? '';
  }, [activePath, buffers, savedContents, activeFile]);

  const isDirty = useCallback(
    (path: string) => path in buffers && buffers[path] !== (savedContents[path] ?? ''),
    [buffers, savedContents]
  );

  const dirtyPaths = useMemo(
    () => Object.keys(buffers).filter((p) => buffers[p] !== (savedContents[p] ?? '')),
    [buffers, savedContents]
  );

  const filteredFiles = useMemo(() => {
    const q = filterText.trim().toLowerCase();
    if (!q) return files;
    return files.filter((f) => f.path.toLowerCase().includes(q));
  }, [files, filterText]);

  const fileTree = useMemo(() => buildFileTree(filteredFiles), [filteredFiles]);

  const lineCount = useMemo(() => Math.max(1, activeContent.split('\n').length), [activeContent]);

  const openFile = (path: string) => {
    setActivePath(path);
    setOpenTabs((prev) => (prev.includes(path) ? prev : [...prev, path]));
    setCursorPos({ line: 1, col: 1 });
  };

  const closeTab = (path: string, e: React.MouseEvent) => {
    e.stopPropagation();
    if (isDirty(path) && !confirm(`Discard unsaved changes in "${path}"?`)) {
      return;
    }
    setBuffers((prev) => {
      const next = { ...prev };
      delete next[path];
      return next;
    });
    setOpenTabs((prev) => {
      const remaining = prev.filter((p) => p !== path);
      if (activePath === path) {
        setActivePath(remaining[remaining.length - 1] || null);
      }
      return remaining;
    });
  };

  const handleBufferChange = (nextText: string) => {
    if (!activePath) return;
    setBuffers((prev) => ({ ...prev, [activePath]: nextText }));
  };

  const handleSaveFile = useCallback(
    async (pathToSave?: string, contentOverride?: string) => {
      const targetPath = pathToSave || activePath;
      if (!targetPath) return;
      const contentToWrite =
        contentOverride !== undefined
          ? contentOverride
          : targetPath in buffers
          ? buffers[targetPath]
          : savedContents[targetPath] ?? '';

      setIsSaving(true);
      setFeedback(null);
      try {
        const res = await api.saveWorkspaceFile(projectId, {
          path: targetPath,
          content: contentToWrite,
          mode: 'upsert',
          create_snapshot: true,
        });
        setBuffers((prev) => {
          const next = { ...prev };
          delete next[targetPath];
          return next;
        });
        await refreshWorkspaceFiles(targetPath);
        if (onWorkspaceMutated) await onWorkspaceMutated();
        if (res.preview_reloaded && onPreviewReloaded) onPreviewReloaded();
        if (showHistory) await loadSnapshots();
        setFeedback({
          type: 'success',
          message:
            res.message +
            (res.preview_reloaded ? ' Live preview restarted with your updates.' : ''),
        });
      } catch (err: any) {
        setFeedback({ type: 'error', message: err.message || `Failed to save ${targetPath}` });
      } finally {
        setIsSaving(false);
      }
    },
    [
      activePath,
      buffers,
      savedContents,
      projectId,
      refreshWorkspaceFiles,
      onWorkspaceMutated,
      onPreviewReloaded,
      showHistory,
      loadSnapshots,
    ]
  );

  const handleDiscardFile = () => {
    if (!activePath) return;
    setBuffers((prev) => {
      const next = { ...prev };
      delete next[activePath];
      return next;
    });
    setFeedback({ type: 'info', message: `Reverted unsaved changes in '${activePath}'.` });
  };

  const handleCreateFile = async (e: React.FormEvent) => {
    e.preventDefault();
    const cleanPath = newFilePath.trim().replace(/^\/+/, '');
    if (!cleanPath) return;

    setIsSaving(true);
    setFeedback(null);
    try {
      const starter = getStarterTemplate(cleanPath);
      const res = await api.saveWorkspaceFile(projectId, {
        path: cleanPath,
        content: starter,
        mode: 'create',
        create_snapshot: true,
      });
      setShowNewFileForm(false);
      setNewFilePath('');
      await refreshWorkspaceFiles(res.file?.path || cleanPath);
      if (onWorkspaceMutated) await onWorkspaceMutated();
      setFeedback({ type: 'success', message: `Created '${res.file?.path || cleanPath}'.` });
    } catch (err: any) {
      setFeedback({ type: 'error', message: err.message || 'Failed to create file.' });
    } finally {
      setIsSaving(false);
    }
  };

  const handleUploadFiles = async (fileList: FileList | null) => {
    if (!fileList || fileList.length === 0) return;
    const selected = Array.from(fileList);
    setIsUploading(true);
    setFeedback(null);
    try {
      const customPaths = selected.map((f) => {
        const webkitRel = (f as any).webkitRelativePath as string | undefined;
        const base = webkitRel && webkitRel.length > 0 ? webkitRel : f.name;
        const dir = uploadTargetDir.trim().replace(/^\/+|\/+$/g, '');
        return dir && !base.includes('/') ? `${dir}/${base}` : base;
      });
      const res = await api.uploadWorkspaceFiles(
        projectId,
        selected,
        uploadTargetDir.trim(),
        overwriteOnUpload,
        customPaths
      );
      const firstPath = res.files?.[0]?.path || null;
      // Clear any stale dirty buffers for overwritten files
      setBuffers((prev) => {
        const next = { ...prev };
        (res.files_replaced || []).forEach((p: string) => delete next[p]);
        return next;
      });
      await refreshWorkspaceFiles(firstPath);
      if (onWorkspaceMutated) await onWorkspaceMutated();
      if (res.preview_reloaded && onPreviewReloaded) onPreviewReloaded();
      if (showHistory) await loadSnapshots();
      setFeedback({
        type: 'success',
        message:
          res.message +
          (res.preview_reloaded ? ' Live preview restarted.' : ''),
      });
    } catch (err: any) {
      setFeedback({ type: 'error', message: err.message || 'File upload failed.' });
    } finally {
      setIsUploading(false);
      if (uploadInputRef.current) uploadInputRef.current.value = '';
    }
  };

  const handleReplaceCurrentFromDisk = async (fileList: FileList | null) => {
    if (!fileList || fileList.length === 0 || !activePath) return;
    const localFile = fileList[0];
    setIsUploading(true);
    setFeedback(null);
    try {
      const text = await localFile.text();
      await handleSaveFile(activePath, text);
    } catch (err: any) {
      setFeedback({ type: 'error', message: err.message || 'Failed to read selected file.' });
    } finally {
      setIsUploading(false);
      if (replaceSingleInputRef.current) replaceSingleInputRef.current.value = '';
    }
  };

  const handleConfirmRename = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!renamingPath || !renameTargetPath.trim()) return;
    const newClean = renameTargetPath.trim().replace(/^\/+/, '');
    if (newClean === renamingPath) {
      setRenamingPath(null);
      return;
    }
    setIsSaving(true);
    setFeedback(null);
    try {
      const res = await api.renameWorkspaceFile(projectId, renamingPath, newClean, false);
      setBuffers((prev) => {
        const next = { ...prev };
        if (renamingPath in next) {
          next[newClean] = next[renamingPath];
          delete next[renamingPath];
        }
        return next;
      });
      setOpenTabs((prev) => prev.map((p) => (p === renamingPath ? newClean : p)));
      setRenamingPath(null);
      await refreshWorkspaceFiles(newClean);
      if (onWorkspaceMutated) await onWorkspaceMutated();
      if (res.preview_reloaded && onPreviewReloaded) onPreviewReloaded();
      setFeedback({ type: 'success', message: res.message });
    } catch (err: any) {
      setFeedback({ type: 'error', message: err.message || 'Rename failed.' });
    } finally {
      setIsSaving(false);
    }
  };

  const handleDeleteFile = async (pathToDelete: string) => {
    if (!confirm(`Delete "${pathToDelete}" from workspace? (A snapshot will be saved so you can roll back.)`)) {
      return;
    }
    setIsSaving(true);
    setFeedback(null);
    try {
      const res = await api.deleteWorkspaceFile(projectId, pathToDelete);
      setBuffers((prev) => {
        const next = { ...prev };
        delete next[pathToDelete];
        return next;
      });
      setOpenTabs((prev) => prev.filter((p) => p !== pathToDelete));
      await refreshWorkspaceFiles();
      if (onWorkspaceMutated) await onWorkspaceMutated();
      if (res.preview_reloaded && onPreviewReloaded) onPreviewReloaded();
      if (showHistory) await loadSnapshots();
      setFeedback({ type: 'success', message: res.message });
    } catch (err: any) {
      setFeedback({ type: 'error', message: err.message || 'Delete failed.' });
    } finally {
      setIsSaving(false);
    }
  };

  const handleRollback = async (version: number) => {
    if (!confirm(`Roll back workspace files to snapshot v${version}?`)) return;
    setRollingBackVersion(version);
    setFeedback(null);
    try {
      const res = await api.rollbackProjectChange(projectId, version);
      if (res.success) {
        setBuffers({});
        await refreshWorkspaceFiles(activePath);
        if (onWorkspaceMutated) await onWorkspaceMutated();
        if (res.preview_reloaded && onPreviewReloaded) onPreviewReloaded();
        await loadSnapshots();
        setFeedback({ type: 'success', message: res.message || `Rolled back to v${version}.` });
      } else {
        setFeedback({ type: 'error', message: res.error || 'Rollback failed.' });
      }
    } catch (err: any) {
      setFeedback({ type: 'error', message: err.message || 'Rollback failed.' });
    } finally {
      setRollingBackVersion(null);
    }
  };

  const handleFindNext = () => {
    if (!findQuery || !textareaRef.current) return;
    const el = textareaRef.current;
    const content = activeContent;
    const startIdx = el.selectionEnd || 0;
    let idx = content.indexOf(findQuery, startIdx);
    if (idx === -1) {
      idx = content.indexOf(findQuery, 0);
    }
    if (idx !== -1) {
      el.focus();
      el.setSelectionRange(idx, idx + findQuery.length);
      updateCursorPosition(el);
    } else {
      setFeedback({ type: 'info', message: `No match for "${findQuery}" in ${activePath}.` });
    }
  };

  const handleReplaceAll = () => {
    if (!findQuery || !activePath) return;
    if (!activeContent.includes(findQuery)) {
      setFeedback({ type: 'info', message: `No occurrences of "${findQuery}" found.` });
      return;
    }
    const updated = activeContent.split(findQuery).join(replaceQuery);
    handleBufferChange(updated);
    setFeedback({ type: 'info', message: `Replaced all occurrences in buffer. Press Save (Ctrl+S) to commit.` });
  };

  const updateCursorPosition = (el: HTMLTextAreaElement) => {
    const pos = el.selectionStart || 0;
    const before = el.value.slice(0, pos);
    const lines = before.split('\n');
    setCursorPos({ line: lines.length, col: lines[lines.length - 1].length + 1 });
  };

  const handleEditorKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 's') {
      e.preventDefault();
      handleSaveFile();
      return;
    }
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'f') {
      e.preventDefault();
      setShowFindBar(true);
      return;
    }

    const el = e.currentTarget;
    const indentUnit = activePath?.endsWith('.py') ? '    ' : '  ';

    if (e.key === 'Tab') {
      e.preventDefault();
      const start = el.selectionStart;
      const end = el.selectionEnd;
      const val = el.value;

      if (start === end && !e.shiftKey) {
        const nextVal = val.slice(0, start) + indentUnit + val.slice(end);
        handleBufferChange(nextVal);
        requestAnimationFrame(() => {
          el.selectionStart = el.selectionEnd = start + indentUnit.length;
          updateCursorPosition(el);
        });
      } else {
        const lineStart = val.lastIndexOf('\n', start - 1) + 1;
        const lineEndRaw = val.indexOf('\n', end);
        const lineEnd = lineEndRaw === -1 ? val.length : lineEndRaw;
        const block = val.slice(lineStart, lineEnd);
        const lines = block.split('\n');
        const transformed = lines
          .map((line) => {
            if (e.shiftKey) {
              if (line.startsWith(indentUnit)) return line.slice(indentUnit.length);
              if (line.startsWith('\t')) return line.slice(1);
              return line.replace(/^ {1,2}/, '');
            }
            return indentUnit + line;
          })
          .join('\n');
        const nextVal = val.slice(0, lineStart) + transformed + val.slice(lineEnd);
        handleBufferChange(nextVal);
        requestAnimationFrame(() => {
          el.selectionStart = lineStart;
          el.selectionEnd = lineStart + transformed.length;
          updateCursorPosition(el);
        });
      }
      return;
    }

    if (e.key === 'Enter') {
      const start = el.selectionStart;
      const val = el.value;
      const lineStart = val.lastIndexOf('\n', start - 1) + 1;
      const currentLine = val.slice(lineStart, start);
      const match = currentLine.match(/^(\s+)/);
      const baseIndent = match ? match[1] : '';
      const extraIndent = currentLine.trimEnd().endsWith(':') || currentLine.trimEnd().endsWith('{') ? indentUnit : '';
      if (baseIndent || extraIndent) {
        e.preventDefault();
        const insert = '\n' + baseIndent + extraIndent;
        const nextVal = val.slice(0, start) + insert + val.slice(el.selectionEnd);
        handleBufferChange(nextVal);
        requestAnimationFrame(() => {
          el.selectionStart = el.selectionEnd = start + insert.length;
          updateCursorPosition(el);
        });
      }
    }
  };

  const renderTreeNodes = (nodes: TreeNode[], depth = 0): React.ReactNode =>
    nodes.map((node) => {
      if (node.isDir) {
        const isOpen = expandedDirs[node.path] !== false;
        return (
          <div key={`dir-${node.path}`}>
            <button
              type="button"
              onClick={() => setExpandedDirs((prev) => ({ ...prev, [node.path]: !isOpen }))}
              style={{ paddingLeft: `${8 + depth * 12}px` }}
              className="w-full flex items-center gap-1.5 py-1.5 pr-2 text-left text-xs text-slate-300 hover:bg-surface-400/70 rounded-lg transition-colors"
            >
              {isOpen ? (
                <ChevronDown className="h-3.5 w-3.5 text-slate-500 shrink-0" />
              ) : (
                <ChevronRight className="h-3.5 w-3.5 text-slate-500 shrink-0" />
              )}
              {isOpen ? (
                <FolderOpen className="h-3.5 w-3.5 text-amber-400 shrink-0" />
              ) : (
                <Folder className="h-3.5 w-3.5 text-amber-400 shrink-0" />
              )}
              <span className="truncate font-medium">{node.name}</span>
            </button>
            {isOpen && <div>{renderTreeNodes(node.children, depth + 1)}</div>}
          </div>
        );
      }

      const filePath = node.path;
      const isSelected = activePath === filePath;
      const dirty = isDirty(filePath);

      if (renamingPath === filePath) {
        return (
          <form
            key={`rename-${filePath}`}
            onSubmit={handleConfirmRename}
            style={{ paddingLeft: `${12 + depth * 12}px` }}
            className="flex items-center gap-1 py-1 pr-1"
          >
            <input
              type="text"
              autoFocus
              value={renameTargetPath}
              onChange={(e) => setRenameTargetPath(e.target.value)}
              className="flex-1 min-w-0 rounded border border-brand-500 bg-black/70 px-1.5 py-0.5 text-[11px] font-mono text-white focus:outline-none"
            />
            <button
              type="submit"
              className="p-1 text-accent-emerald hover:text-emerald-300"
              title="Confirm rename"
            >
              <Check className="h-3 w-3" />
            </button>
            <button
              type="button"
              onClick={() => setRenamingPath(null)}
              className="p-1 text-slate-400 hover:text-white"
              title="Cancel"
            >
              <X className="h-3 w-3" />
            </button>
          </form>
        );
      }

      return (
        <div
          key={`file-${filePath}`}
          style={{ paddingLeft: `${12 + depth * 12}px` }}
          className={`group flex items-center justify-between gap-1 py-1.5 pr-1.5 rounded-lg cursor-pointer text-xs transition-colors ${
            isSelected
              ? 'bg-brand-600/25 text-white border border-brand-500/40'
              : 'text-slate-300 hover:bg-surface-400/70 border border-transparent'
          }`}
          onClick={() => openFile(filePath)}
        >
          <div className="flex items-center gap-1.5 min-w-0 flex-1">
            <FileCode className="h-3.5 w-3.5 text-brand-400 shrink-0" />
            <span className="truncate font-mono text-[11px]">{node.name}</span>
            {dirty && (
              <span className="h-2 w-2 rounded-full bg-amber-400 shrink-0" title="Unsaved changes" />
            )}
          </div>
          <div className="hidden group-hover:flex items-center gap-0.5 shrink-0">
            <button
              type="button"
              onClick={(e) => {
                e.stopPropagation();
                setRenamingPath(filePath);
                setRenameTargetPath(filePath);
              }}
              className="p-1 rounded text-slate-400 hover:text-white hover:bg-surface-300"
              title="Rename / Move file"
            >
              <Pencil className="h-3 w-3" />
            </button>
            <button
              type="button"
              onClick={(e) => {
                e.stopPropagation();
                handleDeleteFile(filePath);
              }}
              className="p-1 rounded text-slate-400 hover:text-accent-rose hover:bg-accent-rose/10"
              title="Delete file"
            >
              <Trash2 className="h-3 w-3" />
            </button>
          </div>
        </div>
      );
    });

  return (
    <div className="rounded-2xl border border-border-subtle bg-surface-300/80 shadow-2xl overflow-hidden">
      {/* Top IDE Bar */}
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-border-subtle bg-surface-400/70 px-4 py-3">
        <div className="flex items-center gap-2.5">
          <FileCode className="h-4 w-4 text-brand-400" />
          <span className="text-xs font-bold text-white uppercase tracking-wider">
            Workspace File Editor ({files.length} files)
          </span>
          {dirtyPaths.length > 0 && (
            <span className="rounded-full bg-amber-500/20 border border-amber-400/40 px-2 py-0.5 text-[10px] font-bold text-amber-300">
              {dirtyPaths.length} unsaved
            </span>
          )}
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={() => {
              setShowNewFileForm((v) => !v);
              setFeedback(null);
            }}
            className="btn-press flex items-center gap-1.5 rounded-lg border border-brand-500/40 bg-brand-500/15 px-3 py-1.5 text-xs font-semibold text-brand-200 hover:bg-brand-500/25"
          >
            <FilePlus className="h-3.5 w-3.5" />
            <span>New File</span>
          </button>

          <button
            type="button"
            onClick={() => uploadInputRef.current?.click()}
            disabled={isUploading}
            className="btn-press flex items-center gap-1.5 rounded-lg border border-accent-cyan/40 bg-accent-cyan/15 px-3 py-1.5 text-xs font-semibold text-cyan-200 hover:bg-accent-cyan/25 disabled:opacity-50"
            title="Upload local files from your computer to add or replace workspace files"
          >
            <Upload className="h-3.5 w-3.5" />
            <span>{isUploading ? 'Uploading...' : 'Add / Replace Files'}</span>
          </button>

          <input
            ref={uploadInputRef}
            type="file"
            multiple
            className="hidden"
            onChange={(e) => handleUploadFiles(e.target.files)}
          />
          <input
            ref={replaceSingleInputRef}
            type="file"
            className="hidden"
            onChange={(e) => handleReplaceCurrentFromDisk(e.target.files)}
          />

          <button
            type="button"
            onClick={() => setShowHistory((v) => !v)}
            className={`btn-press flex items-center gap-1.5 rounded-lg border px-3 py-1.5 text-xs font-semibold ${
              showHistory
                ? 'border-brand-500 bg-brand-600/30 text-white'
                : 'border-border-subtle bg-surface-300 text-slate-300 hover:text-white'
            }`}
          >
            <History className="h-3.5 w-3.5" />
            <span>Snapshots</span>
          </button>

          <button
            type="button"
            onClick={() => refreshWorkspaceFiles(activePath)}
            disabled={isRefreshing}
            className="btn-press flex items-center gap-1.5 rounded-lg border border-border-subtle bg-surface-300 px-2.5 py-1.5 text-xs text-slate-300 hover:text-white"
            title="Reload files from workspace"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${isRefreshing ? 'animate-spin' : ''}`} />
          </button>

          {onBuildWithAI && (
            <button
              type="button"
              onClick={onBuildWithAI}
              disabled={isBuilding}
              className="btn-press flex items-center gap-1.5 rounded-lg bg-brand-600 px-3 py-1.5 text-xs font-bold text-white hover:bg-brand-500 disabled:opacity-50"
            >
              <Sparkles className="h-3.5 w-3.5" />
              <span>{isBuilding ? 'Synthesizing...' : 'Regenerate AI'}</span>
            </button>
          )}
        </div>
      </div>

      {/* Feedback Banner */}
      {feedback && (
        <div
          className={`flex items-center justify-between gap-3 px-4 py-2.5 text-xs border-b ${
            feedback.type === 'error'
              ? 'bg-accent-rose/15 border-accent-rose/30 text-rose-200'
              : feedback.type === 'success'
              ? 'bg-accent-emerald/15 border-accent-emerald/30 text-emerald-200'
              : 'bg-brand-500/15 border-brand-500/30 text-brand-200'
          }`}
        >
          <div className="flex items-center gap-2">
            {feedback.type === 'error' ? (
              <AlertCircle className="h-4 w-4 text-accent-rose shrink-0" />
            ) : (
              <CheckCircle2 className="h-4 w-4 text-accent-emerald shrink-0" />
            )}
            <span>{feedback.message}</span>
          </div>
          <button
            type="button"
            onClick={() => setFeedback(null)}
            className="text-slate-400 hover:text-white"
          >
            <X className="h-3.5 w-3.5" />
          </button>
        </div>
      )}

      {/* New File Drawer */}
      {showNewFileForm && (
        <form
          onSubmit={handleCreateFile}
          className="flex flex-wrap items-center gap-2 border-b border-border-subtle bg-[#0a1020] px-4 py-2.5"
        >
          <span className="text-xs font-semibold text-slate-300">New File Path:</span>
          <input
            type="text"
            autoFocus
            value={newFilePath}
            onChange={(e) => setNewFilePath(e.target.value)}
            placeholder="e.g. src/helpers.py or about.html"
            className="flex-1 min-w-[220px] rounded-lg border border-border-subtle bg-surface-400 px-3 py-1.5 text-xs font-mono text-white placeholder-slate-500 focus:outline-none focus:border-brand-500"
          />
          <button
            type="submit"
            disabled={isSaving || !newFilePath.trim()}
            className="btn-press rounded-lg bg-brand-600 px-3 py-1.5 text-xs font-bold text-white hover:bg-brand-500 disabled:opacity-50"
          >
            Create &amp; Open
          </button>
          <button
            type="button"
            onClick={() => {
              setShowNewFileForm(false);
              setNewFilePath('');
            }}
            className="rounded-lg border border-border-subtle bg-surface-400 px-2.5 py-1.5 text-xs text-slate-300 hover:text-white"
          >
            Cancel
          </button>
        </form>
      )}

      {/* Snapshots Rollback Drawer */}
      {showHistory && (
        <div className="border-b border-border-subtle bg-[#090e1a] px-4 py-3 space-y-2 max-h-56 overflow-y-auto">
          <div className="flex items-center justify-between text-xs">
            <span className="font-bold text-white">Workspace Snapshot History ({snapshots.length})</span>
            <button
              type="button"
              onClick={() => setShowHistory(false)}
              className="text-slate-400 hover:text-white"
            >
              <X className="h-3.5 w-3.5" />
            </button>
          </div>
          {snapshots.length === 0 ? (
            <p className="text-[11px] text-slate-400">
              No snapshots yet. Every file edit, upload, rename, or delete automatically records a snapshot here.
            </p>
          ) : (
            <div className="space-y-1.5">
              {snapshots
                .slice()
                .reverse()
                .map((snap: any) => (
                  <div
                    key={snap.version}
                    className="flex items-center justify-between gap-2 rounded-lg border border-border-subtle bg-surface-400/50 px-3 py-2 text-xs"
                  >
                    <div className="min-w-0">
                      <div className="flex items-center gap-2">
                        <span className="font-mono font-bold text-brand-300">v{snap.version}</span>
                        <span className="truncate text-slate-200">{snap.instruction}</span>
                      </div>
                      <span className="text-[10px] text-slate-400">
                        {new Date(snap.timestamp).toLocaleString()} &bull; {snap.files_backed_up?.length || 0} files
                      </span>
                    </div>
                    <button
                      type="button"
                      onClick={() => handleRollback(snap.version)}
                      disabled={rollingBackVersion === snap.version}
                      className="btn-press flex items-center gap-1 rounded-md border border-border-subtle bg-surface-300 px-2.5 py-1 text-[11px] font-semibold text-slate-200 hover:text-white shrink-0"
                    >
                      <RotateCcw className="h-3 w-3" />
                      <span>{rollingBackVersion === snap.version ? 'Restoring...' : 'Restore'}</span>
                    </button>
                  </div>
                ))}
            </div>
          )}
        </div>
      )}

      {/* Main Split IDE Body */}
      <div className="grid grid-cols-1 lg:grid-cols-12 min-h-[600px]">
        {/* Left Explorer Sidebar */}
        <div
          onDragOver={(e) => {
            e.preventDefault();
            setIsDragging(true);
          }}
          onDragLeave={() => setIsDragging(false)}
          onDrop={(e) => {
            e.preventDefault();
            setIsDragging(false);
            handleUploadFiles(e.dataTransfer.files);
          }}
          className={`lg:col-span-3 border-b lg:border-b-0 lg:border-r border-border-subtle bg-[#0a0f1c] flex flex-col ${
            isDragging ? 'ring-2 ring-inset ring-accent-cyan bg-accent-cyan/10' : ''
          }`}
        >
          <div className="p-2.5 border-b border-border-subtle space-y-2">
            <div className="relative">
              <Search className="h-3.5 w-3.5 text-slate-500 absolute left-2.5 top-2" />
              <input
                type="text"
                value={filterText}
                onChange={(e) => setFilterText(e.target.value)}
                placeholder="Filter workspace files..."
                className="w-full rounded-lg border border-border-subtle bg-surface-400/80 pl-8 pr-2.5 py-1.5 text-xs text-white placeholder-slate-500 focus:outline-none focus:border-brand-500"
              />
            </div>

            <div className="flex items-center gap-1.5 text-[10px] text-slate-400">
              <input
                type="text"
                value={uploadTargetDir}
                onChange={(e) => setUploadTargetDir(e.target.value)}
                placeholder="Upload folder (optional)"
                className="flex-1 min-w-0 rounded border border-border-subtle bg-surface-400/60 px-2 py-1 text-[10px] font-mono text-slate-200 placeholder-slate-500 focus:outline-none"
              />
              <label className="flex items-center gap-1 cursor-pointer select-none whitespace-nowrap" title="Replace existing files with matching names">
                <input
                  type="checkbox"
                  checked={overwriteOnUpload}
                  onChange={(e) => setOverwriteOnUpload(e.target.checked)}
                  className="rounded border-slate-600"
                />
                <span>Replace</span>
              </label>
            </div>
          </div>

          <div className="flex-1 overflow-y-auto p-2 space-y-0.5 max-h-[460px] lg:max-h-[540px]">
            {fileTree.length > 0 ? (
              renderTreeNodes(fileTree)
            ) : (
              <div className="text-center py-10 px-3 text-xs text-slate-500 space-y-2">
                <p>No workspace files found{filterText ? ` matching "${filterText}"` : ''}.</p>
                <p className="text-[11px]">
                  Click <strong>New File</strong> or drop files here to add them to {projectName}.
                </p>
              </div>
            )}
          </div>

          <div className="border-t border-border-subtle px-3 py-2 text-[10px] text-slate-500 text-center">
            Drag &amp; drop files here to add or replace
          </div>
        </div>

        {/* Right Code Editor Pane */}
        <div className="lg:col-span-9 flex flex-col bg-[#060911]">
          {/* Open File Tabs */}
          {openTabs.length > 0 && (
            <div className="flex items-center overflow-x-auto border-b border-border-subtle bg-surface-400/50">
              {openTabs.map((tabPath) => {
                const active = tabPath === activePath;
                const dirty = isDirty(tabPath);
                const label = tabPath.split('/').pop() || tabPath;
                return (
                  <div
                    key={tabPath}
                    onClick={() => setActivePath(tabPath)}
                    title={tabPath}
                    className={`flex items-center gap-2 px-3.5 py-2 text-xs font-mono cursor-pointer border-r border-border-subtle shrink-0 transition-colors ${
                      active
                        ? 'bg-[#060911] text-white border-t-2 border-t-brand-500'
                        : 'text-slate-400 hover:text-slate-200 hover:bg-surface-400/70'
                    }`}
                  >
                    <span className="truncate max-w-[160px]">{label}</span>
                    {dirty && <span className="h-2 w-2 rounded-full bg-amber-400" />}
                    <button
                      type="button"
                      onClick={(e) => closeTab(tabPath, e)}
                      className="text-slate-500 hover:text-white rounded p-0.5"
                      title="Close tab"
                    >
                      <X className="h-3 w-3" />
                    </button>
                  </div>
                );
              })}
            </div>
          )}

          {activePath && activeFile ? (
            <>
              {/* Active File Toolbar */}
              <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border-subtle bg-[#0b101d] px-3.5 py-2">
                <div className="flex flex-wrap items-center gap-2 min-w-0">
                  <span className="font-mono text-xs font-bold text-brand-300 truncate">
                    {activePath}
                  </span>
                  <span className="rounded bg-surface-400 px-1.5 py-0.5 text-[10px] font-mono text-slate-300">
                    {getLanguageBadge(activePath, activeFile.language)}
                  </span>
                  <span className="rounded bg-brand-500/15 border border-brand-500/30 px-1.5 py-0.5 text-[10px] font-mono text-brand-200">
                    v{activeFile.version || 1}
                  </span>
                  <span className="text-[11px] font-mono text-slate-500">
                    Ln {cursorPos.line}, Col {cursorPos.col} &bull; {lineCount} lines
                  </span>
                </div>

                <div className="flex flex-wrap items-center gap-1.5">
                  <button
                    type="button"
                    onClick={() => setShowFindBar((v) => !v)}
                    className={`btn-press flex items-center gap-1 rounded-md border px-2 py-1 text-[11px] ${
                      showFindBar
                        ? 'border-brand-500 bg-brand-500/20 text-white'
                        : 'border-border-subtle bg-surface-400 text-slate-300 hover:text-white'
                    }`}
                    title="Find & Replace (Ctrl+F)"
                  >
                    <Search className="h-3 w-3" />
                    <span>Find</span>
                  </button>

                  <button
                    type="button"
                    onClick={() => setWordWrap((v) => !v)}
                    className={`btn-press flex items-center gap-1 rounded-md border px-2 py-1 text-[11px] ${
                      wordWrap
                        ? 'border-brand-500 bg-brand-500/20 text-white'
                        : 'border-border-subtle bg-surface-400 text-slate-300 hover:text-white'
                    }`}
                    title="Toggle word wrap"
                  >
                    <WrapText className="h-3 w-3" />
                    <span>Wrap</span>
                  </button>

                  <button
                    type="button"
                    onClick={() => replaceSingleInputRef.current?.click()}
                    disabled={isUploading || isSaving}
                    className="btn-press flex items-center gap-1 rounded-md border border-border-subtle bg-surface-400 px-2.5 py-1 text-[11px] font-semibold text-cyan-200 hover:text-white"
                    title="Replace this file's contents using a file from your computer"
                  >
                    <Replace className="h-3 w-3" />
                    <span>Replace File</span>
                  </button>

                  {isDirty(activePath) && (
                    <button
                      type="button"
                      onClick={handleDiscardFile}
                      className="btn-press rounded-md border border-border-subtle bg-surface-400 px-2.5 py-1 text-[11px] text-slate-300 hover:text-white"
                    >
                      Discard
                    </button>
                  )}

                  <button
                    type="button"
                    onClick={() => handleSaveFile()}
                    disabled={isSaving || !isDirty(activePath)}
                    className="btn-press flex items-center gap-1.5 rounded-md bg-accent-emerald px-3 py-1 text-[11px] font-bold text-slate-950 hover:bg-emerald-400 disabled:opacity-40"
                    title="Save file to workspace (Ctrl+S)"
                  >
                    <Save className="h-3 w-3" />
                    <span>{isSaving ? 'Saving...' : 'Save (Ctrl+S)'}</span>
                  </button>
                </div>
              </div>

              {/* Find & Replace Inline Bar */}
              {showFindBar && (
                <div className="flex flex-wrap items-center gap-2 border-b border-border-subtle bg-surface-400/70 px-3.5 py-2 text-xs">
                  <input
                    type="text"
                    value={findQuery}
                    onChange={(e) => setFindQuery(e.target.value)}
                    placeholder="Find text..."
                    className="rounded border border-border-subtle bg-black/60 px-2.5 py-1 text-xs font-mono text-white focus:outline-none focus:border-brand-500"
                  />
                  <input
                    type="text"
                    value={replaceQuery}
                    onChange={(e) => setReplaceQuery(e.target.value)}
                    placeholder="Replace with..."
                    className="rounded border border-border-subtle bg-black/60 px-2.5 py-1 text-xs font-mono text-white focus:outline-none focus:border-brand-500"
                  />
                  <button
                    type="button"
                    onClick={handleFindNext}
                    className="rounded border border-border-subtle bg-surface-300 px-2.5 py-1 text-[11px] text-slate-200 hover:text-white"
                  >
                    Find Next
                  </button>
                  <button
                    type="button"
                    onClick={handleReplaceAll}
                    className="rounded border border-brand-500/40 bg-brand-500/20 px-2.5 py-1 text-[11px] font-semibold text-brand-200 hover:bg-brand-500/30"
                  >
                    Replace All
                  </button>
                  <button
                    type="button"
                    onClick={() => setShowFindBar(false)}
                    className="ml-auto text-slate-400 hover:text-white"
                  >
                    <X className="h-3.5 w-3.5" />
                  </button>
                </div>
              )}

              {/* Code Editor Surface with Synced Line Numbers */}
              <div className="relative flex flex-1 min-h-[480px] max-h-[560px] overflow-hidden font-mono text-[12px] leading-[1.6]">
                <div
                  ref={gutterRef}
                  aria-hidden="true"
                  className="select-none overflow-hidden bg-[#080c16] border-r border-border-subtle/70 py-3 px-2.5 text-right text-slate-600 min-w-[46px]"
                >
                  {Array.from({ length: lineCount }, (_, i) => (
                    <div key={i}>{i + 1}</div>
                  ))}
                </div>

                <textarea
                  ref={textareaRef}
                  value={activeContent}
                  onChange={(e) => handleBufferChange(e.target.value)}
                  onKeyDown={handleEditorKeyDown}
                  onClick={(e) => updateCursorPosition(e.currentTarget)}
                  onKeyUp={(e) => updateCursorPosition(e.currentTarget)}
                  onScroll={(e) => {
                    if (gutterRef.current) {
                      gutterRef.current.scrollTop = e.currentTarget.scrollTop;
                    }
                  }}
                  spellCheck={false}
                  autoCapitalize="off"
                  autoCorrect="off"
                  wrap={wordWrap ? 'soft' : 'off'}
                  className="flex-1 resize-none bg-[#060911] p-3 text-slate-100 focus:outline-none overflow-auto font-mono text-[12px] leading-[1.6] selection:bg-brand-500/40"
                />
              </div>
            </>
          ) : (
            <div className="flex-1 flex flex-col items-center justify-center p-10 text-center text-xs text-slate-400 space-y-3">
              <FileCode className="h-10 w-10 text-slate-600" />
              <p>Select a file on the left to edit, or create/upload a new workspace file.</p>
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  onClick={() => setShowNewFileForm(true)}
                  className="btn-press rounded-lg bg-brand-600 px-3.5 py-2 text-xs font-bold text-white hover:bg-brand-500"
                >
                  + Create File
                </button>
                <button
                  type="button"
                  onClick={() => uploadInputRef.current?.click()}
                  className="btn-press rounded-lg border border-border-subtle bg-surface-400 px-3.5 py-2 text-xs font-semibold text-slate-200 hover:text-white"
                >
                  Upload Local Files
                </button>
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
