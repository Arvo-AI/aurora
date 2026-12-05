"use client";

import React, { useState, useEffect, useMemo } from 'react';
import { Button } from "@/components/ui/button";
import { Brain, ChevronDown } from 'lucide-react';
import { useQuery, jsonFetcher } from '@/lib/query';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip";

interface ModelOption {
  id: string;
  name: string;
  displayName: string;
  provider: string;
  tier: 'free' | 'pro' | 'premium';
  contextLength: string;
  hasReasoning: boolean;
  isSlow?: boolean;
}

interface ModelSelectorProps {
  selectedModel: string;
  onModelChange: (modelId: string) => void;
  className?: string;
  disabled?: boolean;
}

// Pricing information mapping (input/output per 1M tokens)
const modelPricing: Record<string, string> = {
  'openai/gpt-6-astra': 'Premium Cost ($10/$50 per 1M)',
  'openai/gpt-5.6-sol': 'High Cost ($4/$20 per 1M)',
  'openai/gpt-5.6-terra': 'Medium Cost ($2/$12 per 1M)',
  'openai/gpt-5.6-luna': 'Lowest Cost ($0.20/$1.20 per 1M)',
  'openai/gpt-5.5': 'Premium Cost ($5/$30 per 1M)',
  'anthropic/claude-fable-5.1': 'Premium Cost ($10/$50 per 1M)',
  'anthropic/claude-fable-5': 'Premium Cost ($10/$50 per 1M)',
  'anthropic/claude-opus-5.5': 'High Cost ($4/$20 per 1M)',
  'anthropic/claude-sonnet-5': 'Medium Cost ($2/$10 per 1M)',
  'anthropic/claude-haiku-5.5': 'Lowest Cost ($0.10/$0.50 per 1M up to 100K prompt tokens; $0.50/$2.50 above)',
  'anthropic/claude-sonnet-4.6': 'Medium Cost ($3/$15 per 1M)',
  'anthropic/claude-opus-4.7': 'High Cost ($5/$25 per 1M)',
  'google/gemini-4-neon': 'Medium Cost ($3/$15 per 1M)',
  'google/gemini-4-argon': 'Medium Cost ($2/$10 per 1M)',
  'google/gemini-3.8-flash': 'Low Cost ($0.75/$3.75 per 1M)',
  'google/gemini-3.5-flash': 'Low Cost ($0.50/$3 per 1M)',
  'google/gemini-3.1-pro-preview': 'Medium Cost ($2/$12 per 1M)',
  'google/gemini-2.5-pro': 'Medium Cost ($1.25/$10 per 1M)',
  'google/gemini-2.5-flash': 'Low Cost ($0.30/$2.50 per 1M)',
  'vertex/gemini-4-neon': 'Medium Cost ($3/$15 per 1M)',
  'vertex/gemini-4-argon': 'Medium Cost ($2/$10 per 1M)',
  'vertex/gemini-3.8-flash': 'Low Cost ($0.75/$3.75 per 1M)',
  'vertex/gemini-3.6-flash': 'Low Cost ($0.75/$3.75 per 1M)',
  'vertex/gemini-3.5-flash-lite': 'Lowest Cost ($0.30/$2.50 per 1M)',
};

type ModelTier = ModelOption['tier'];
type ModelOverrides = Partial<Pick<ModelOption, 'hasReasoning' | 'isSlow' | 'contextLength'>>;

// Display label for each id prefix, so rows below don't repeat the provider name.
const providerLabels: Record<string, string> = {
  openai: 'OpenAI',
  anthropic: 'Anthropic',
  google: 'Google',
  vertex: 'Vertex',
  ollama: 'Ollama',
};

// Catalog rows: [id, displayName, tier, overrides?]. `name`, `provider`, and the
// 1M context / reasoning defaults are derived from the id below, so adding a model
// stays a one-liner instead of another near-identical object literal.
const modelCatalog: Array<[string, string, ModelTier, ModelOverrides?]> = [
  ['anthropic/claude-fable-5.1', 'Claude Fable 5.1', 'premium', { isSlow: true }],
  ['anthropic/claude-fable-5', 'Claude Fable 5', 'premium', { isSlow: true }],
  ['anthropic/claude-opus-5.5', 'Claude Opus 5.5', 'premium', { isSlow: true }],
  ['anthropic/claude-sonnet-5', 'Claude Sonnet 5', 'pro'],
  ['anthropic/claude-haiku-5.5', 'Claude Haiku 5.5', 'free'],
  ['openai/gpt-6-astra', 'GPT-6 Astra', 'premium'],
  ['openai/gpt-5.6-sol', 'GPT-5.6 Sol', 'premium'],
  ['openai/gpt-5.6-terra', 'GPT-5.6 Terra', 'pro'],
  ['openai/gpt-5.6-luna', 'GPT-5.6 Luna', 'free'],
  ['openai/gpt-5.5', 'GPT-5.5', 'premium'],
  ['anthropic/claude-sonnet-4.6', 'Claude Sonnet 4.6', 'pro'],
  ['anthropic/claude-opus-4.7', 'Claude Opus 4.7', 'premium', { isSlow: true }],
  ['google/gemini-4-neon', 'Gemini 4 Neon', 'pro', { isSlow: true }],
  ['google/gemini-4-argon', 'Gemini 4 Argon', 'pro'],
  ['google/gemini-3.8-flash', 'Gemini 3.8 Flash', 'free'],
  ['google/gemini-3.5-flash', 'Gemini 3.5 Flash', 'free'],
  ['google/gemini-3.1-pro-preview', 'Gemini 3.1 Pro', 'pro'],
  ['google/gemini-2.5-pro', 'Gemini 2.5 Pro', 'pro'],
  ['google/gemini-2.5-flash', 'Gemini 2.5 Flash', 'free'],
  // Vertex-only — 3.6 Flash and 3.5 Flash-Lite were tested on Vertex, not Google AI.
  ['vertex/gemini-3.6-flash', 'Gemini 3.6 Flash', 'free'],
  ['vertex/gemini-3.5-flash-lite', 'Gemini 3.5 Flash-Lite', 'free', { hasReasoning: false }],
];

const modelOptions: ModelOption[] = modelCatalog.map(([id, displayName, tier, overrides]) => {
  const [prefix, name] = id.split('/');
  return {
    id,
    name,
    displayName,
    provider: providerLabels[prefix] ?? prefix,
    tier,
    contextLength: '1M',
    hasReasoning: true,
    ...overrides,
  };
});

interface PickerConfig {
  prefixes: string[] | null;
  /** Ollama model ids this deployment runs; the cloud catalog has none. */
  localModels?: string[];
}

function localModelOption(id: string): ModelOption {
  const name = id.split('/').slice(1).join('/');
  return {
    id,
    name,
    displayName: name,
    provider: providerLabels.ollama,
    tier: 'free',
    contextLength: 'Local',
    hasReasoning: false,
  };
}

/** The picker entries one catalog model contributes under the active provider prefixes. */
function catalogOptions(model: ModelOption, prefixes: string[]): ModelOption[] {
  const prefix = model.id.split('/')[0];
  const out: ModelOption[] = [];
  if (prefix === 'openai' && prefixes.includes('openai')) {
    out.push(model);
  } else if (prefix === 'anthropic' && (prefixes.includes('anthropic') || prefixes.includes('bedrock'))) {
    out.push(model);
  } else if (prefix === 'google') {
    if (prefixes.includes('google')) out.push(model);
    if (prefixes.includes('vertex')) {
      out.push({ ...model, id: `vertex/${model.name}` });
    }
  } else if (prefix === 'vertex' && prefixes.includes('vertex')) {
    out.push(model);
  }
  return out;
}

function localModelOptions(prefixes: string[], localModels: string[]): ModelOption[] {
  if (!prefixes.includes('ollama')) return [];
  return localModels.filter((id) => id.startsWith('ollama/')).map(localModelOption);
}

function modelsForPrefixes(prefixes: string[] | null, localModels: string[] = []): ModelOption[] {
  // OpenRouter / no keys: full catalog minus Vertex-only ids (those are not Google AI / OpenRouter picks).
  if (!prefixes) {
    return modelOptions.filter((m) => m.id.split('/')[0] !== 'vertex');
  }

  const out = modelOptions.flatMap((model) => catalogOptions(model, prefixes));
  return [...out, ...localModelOptions(prefixes, localModels)];
}

export default function ModelSelector({ 
  selectedModel, 
  onModelChange, 
  className = "", 
  disabled = false 
}: ModelSelectorProps) {
  const [isOpen, setIsOpen] = useState(false);
  const { data: picker, error: pickerError } = useQuery<PickerConfig>(
    '/api/llm-config/picker',
    jsonFetcher,
    { staleTime: 60_000 },
  );
  const visibleModels = useMemo(() => {
    if (pickerError) return modelsForPrefixes(null);
    if (!picker) return [];
    return modelsForPrefixes(picker.prefixes, picker.localModels);
  }, [picker, pickerError]);

  // Load saved model from localStorage on mount, then drop anything this
  // deployment cannot actually serve (e.g. GPT under Vertex). Only reconcile
  // once the picker config is known: the error fallback catalog is display-only,
  // so persisting against it would discard a valid saved choice (e.g. Vertex).
  useEffect(() => {
    if (!picker) return;

    const catalog = visibleModels;
    if (catalog.length === 0) return;

    const savedModel = localStorage.getItem('selectedModel');
    const savedName = savedModel?.split('/')[1];
    const candidate = savedModel && catalog.some((m) => m.id === savedModel)
      ? savedModel
      : savedName && catalog.find((m) => m.name === savedName)?.id
        || (catalog.some((m) => m.id === selectedModel) ? selectedModel : catalog[0].id);

    if (candidate !== selectedModel) {
      onModelChange(candidate);
    }
    if (savedModel && savedModel !== candidate) {
      localStorage.removeItem('selectedModel');
    } else if (candidate !== savedModel) {
      localStorage.setItem('selectedModel', candidate);
    }
  }, [picker, visibleModels]);

  const handleModelSelect = (modelId: string) => {
    onModelChange(modelId);
    localStorage.setItem('selectedModel', modelId);
    setIsOpen(false);
  };

  const selectedModelData = visibleModels.find(model => model.id === selectedModel)
    || modelOptions.find(model => model.id === selectedModel)
    || visibleModels[0]
    || modelOptions[0];

  return (
    <TooltipProvider>
      <DropdownMenu open={isOpen} onOpenChange={setIsOpen}>
        <DropdownMenuTrigger asChild>
          <Button 
            variant="ghost" 
            className={`h-6 px-2 justify-between min-w-[120px] max-w-[180px] text-xs font-medium text-foreground hover:bg-muted/50 ${className}`}
            disabled={disabled}
          >
            <div className="flex items-center min-w-0 flex-1">
              {selectedModelData.hasReasoning && (
                <Brain className="w-1 h-1 mr-1" />
              )}
              <span className="truncate flex-1">{selectedModelData.displayName}</span>
            </div>
            <ChevronDown className="h-2.5 w-2.5 ml-1 flex-shrink-0" />
          </Button>
        </DropdownMenuTrigger>
        <DropdownMenuContent className="w-[280px] max-h-[300px] overflow-y-auto" align="end">
          <DropdownMenuLabel className="flex items-center gap-2 text-xs">
            <Brain className="w-4 h-4" />
            Choose Model
          </DropdownMenuLabel>
          <DropdownMenuSeparator />
          
          {visibleModels.map((model) => {
            const pricingInfo = modelPricing[model.id] || modelPricing[`google/${model.name}`];
            return (
              <Tooltip key={model.id}>
                <TooltipTrigger asChild>
                  <DropdownMenuItem
                    onClick={() => handleModelSelect(model.id)}
                    className="p-2 cursor-pointer focus:bg-muted/50 hover:bg-muted/70 transition-colors duration-200"
                  >
                    <div className="flex items-center justify-between w-full">
                      <div className="flex items-center min-w-0 flex-1">
                        {model.hasReasoning && (
                          <Brain className="w-1 h-1 flex-shrink-0 mr-1.5" />
                        )}
                        <div className="min-w-0 flex-1">
                        <span className="font-medium text-xs truncate">{model.displayName}</span>
                      </div>
                    </div>
                    <div className="flex flex-col items-end text-xs text-muted-foreground flex-shrink-0 ml-2">
                      <span className="font-mono">{model.contextLength}</span>
                    </div>
                  </div>
                  </DropdownMenuItem>
                </TooltipTrigger>
                {(pricingInfo || model.isSlow) && (
                  <TooltipContent 
                    className="bg-black text-yellow-400 border-gray-600 text-xs" 
                    side="left"
                    sideOffset={5}
                  >
                    {pricingInfo && <p className="font-medium">{pricingInfo}</p>}
                    {model.isSlow && <p className="font-medium text-orange-400">{pricingInfo ? '• ' : ''}Heavy slow reasoning</p>}
                  </TooltipContent>
                )}
              </Tooltip>
            );
          })}
          
          <DropdownMenuSeparator />
          <div className="p-1.5 text-xs text-muted-foreground text-center">
            AI Model Selection
          </div>
        </DropdownMenuContent>
      </DropdownMenu>
    </TooltipProvider>
  );
} 
