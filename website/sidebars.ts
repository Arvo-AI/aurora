import type {SidebarsConfig} from '@docusaurus/plugin-content-docs';

const sidebars: SidebarsConfig = {
  docsSidebar: [
    {
      type: 'doc',
      id: 'index',
      label: 'Introduction',
    },
    {
      type: 'category',
      label: 'Getting Started',
      collapsed: false,
      items: [
        'getting-started/quickstart',
        'getting-started/dev-setup',
        'getting-started/prod-local',
      ],
    },
    {
      type: 'category',
      label: 'Configuration',
      items: [
        'configuration/environment',
        'configuration/vault',
        'configuration/storage',
        'configuration/command-safety',
        'configuration/model-routing',
        'configuration/sso',
        {
          type: 'category',
          label: 'Data Access',
          items: [
            'configuration/data-access/gcp',
            'configuration/data-access/datadog',
          ],
        },
      ],
    },
    {
      type: 'category',
      label: 'Deployment',
      items: [
        'deployment/docker-compose',
        'deployment/vm-deployment',
        'deployment/install-docker',
        'deployment/kubernetes',
        'deployment/vault-kms-setup',
        'deployment/vault-kms-gcp',
      ],
    },
    {
      type: 'doc',
      id: 'multi-arch-images',
      label: 'Multi-arch Images',
    },
    {
      type: 'category',
      label: 'Architecture',
      items: [
        'architecture/overview',
        'architecture/services',
      ],
    },
    {
      type: 'category',
      label: 'Integrations',
      items: [
        'integrations/connectors',
        'integrations/mcp',
        'integrations/laptop-cli',
        'integrations/custom-mcp-servers',
        'integrations/spinnaker',
        'integrations/servicenow',
        'integrations/oracle-cloud',
        'integrations/platform-alerts',
        'integrations/llm-providers',
      ],
    },
    {
      type: 'doc',
      id: 'troubleshooting',
      label: 'Troubleshooting',
    },
    {
      type: 'doc',
      id: 'faq',
      label: 'FAQ',
    },
  ],
};

export default sidebars;
