import type { NextConfig } from "next";

// Bundle analyzer for performance measurement - only load if available
let withBundleAnalyzer: (config: NextConfig) => NextConfig;
try {
  withBundleAnalyzer = require('@next/bundle-analyzer')({
    enabled: process.env.ANALYZE === 'true',
  });
} catch (error) {
  // If @next/bundle-analyzer is not available, use identity function
  withBundleAnalyzer = (config: NextConfig) => config;
}

// Use server-side backend URL for rewrites and redirects (Docker service name).
// BACKEND_URL (aurora-server:5080) uses Docker DNS directly; NEXT_PUBLIC_BACKEND_URL
// (localhost:5080) goes through Docker NAT and is prone to stale connections.
const backendUrl = process.env.BACKEND_URL || process.env.NEXT_PUBLIC_BACKEND_URL || 'http://localhost:5080';

const nextConfig: NextConfig = {
  typescript: {
    ignoreBuildErrors: true,
  },
  eslint: {
    ignoreDuringBuilds: true,
  },
  experimental: {
    serverActions: {
      bodySizeLimit: "50mb",
    },
    middlewareClientMaxBodySize: "50mb",
  },
  cacheMaxMemorySize: 0,
  poweredByHeader: false,
  webpack: (config, { isServer, dev }) => {
    // Aggressive tree shaking configuration
    if (!isServer && !dev) {
      // Enable aggressive tree shaking
      config.optimization = {
        ...config.optimization,
        usedExports: true,
        sideEffects: false,
        splitChunks: {
          ...config.optimization.splitChunks,
          chunks: 'all',
          cacheGroups: {
            ...config.optimization.splitChunks?.cacheGroups,
            // Separate heavy libraries into their own chunks
            charts: {
              test: /[\\/]node_modules[\\/](recharts|d3-|victory-)[\\/]/,
              name: 'charts',
              chunks: 'all',
              priority: 20,
            },
            ui: {
              test: /[\\/]node_modules[\\/](@radix-ui|lucide-react|framer-motion)[\\/]/,
              name: 'ui-components',
              chunks: 'all', 
              priority: 15,
            },
            editor: {
              test: /[\\/]node_modules[\\/](@codemirror|@lezer)[\\/]/,
              name: 'codemirror',
              chunks: 'all',
              priority: 25,
            },
            vendor: {
              test: /[\\/]node_modules[\\/]/,
              name: 'vendor',
              chunks: 'all',
              priority: 10,
              minSize: 100000, // Only create chunk if > 100kB
            },
          },
        },
      };

      // Configure module resolution for better tree shaking  
      // Note: Don't alias lodash globally as it breaks recharts dependencies
    }

    // Browser bundles must not pull Node builtins.
    if (!isServer) {
      config.resolve.fallback = {
        ...config.resolve.fallback,
        fs: false,
        path: false,
        crypto: false,
        stream: false,
        buffer: false,
        'web-worker': false,
      };
    }
    
    return config;
  },
  async headers() {
    return [
      {
        source: '/(.*)',
        headers: [
          // Tell browsers to close idle connections after 120s, well before
          // Docker Desktop's ~10min silent TCP drop window.
          { key: 'Keep-Alive', value: 'timeout=120' },
          { key: 'X-Frame-Options', value: 'DENY' },
          { key: 'X-Content-Type-Options', value: 'nosniff' },
          { key: 'Referrer-Policy', value: 'strict-origin-when-cross-origin' },
          { key: 'Permissions-Policy', value: 'camera=(), microphone=(), geolocation=()' },
          { key: 'Strict-Transport-Security', value: 'max-age=63072000; includeSubDomains' },
        ],
      },
    ];
  },
  async rewrites() {
    return [
      // Only rewrite /azure/ routes - all /api/ routes are handled by Next.js API routes which proxy to backend
      {
        source: "/azure/:path*",
        destination: `${backendUrl}/azure/:path*`,
      },
      {
        source: "/google-chat/events",
        destination: `${backendUrl}/google-chat/events`,
      },
      // The aurora CLI on an engineer's laptop. It authenticates with its own
      // Bearer token, which the backend checks; there is no session to attach.
      {
        source: "/cli/v1/:path*",
        destination: `${backendUrl}/cli/v1/:path*`,
      },
    ];
  },
  async redirects() {
    return [
      {
        source: "/auth",
        destination: `${backendUrl}/auth`,
        permanent: false, // Use false for temporary redirects (e.g. login)
      },
      // The Monitoring page used to live at /checks. Links already sent and saved keep working.
      { source: "/checks", destination: "/monitor", permanent: false },
      { source: "/checks/:path*", destination: "/monitor/:path*", permanent: false },
    ];
  },
};

export default withBundleAnalyzer(nextConfig);
