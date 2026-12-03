import type { AfterPackContext, Configuration } from 'electron-builder';
import { platform } from 'node:os';
import process from 'node:process';
import { notarize } from '@electron/notarize';
import consola from 'consola';
import { config } from 'dotenv';

const isCI = !!process.env.CI;
/** CI dev builds make only the installers they upload; tar.xz, deb and the updater's macOS zip are for releases. */
const isDevBuild = process.env.ROTKI_DEV_BUILD === 'true';
const includeDebPackage = !isDevBuild && (isCI || !!process.env.LINUX_BUILD_DEB);

const LINUX_TARGETS = isDevBuild ? ['AppImage'] : ['AppImage', 'tar.xz'];

console.log(`\nBuilding on ${platform()}: targeting ${process.arch}\n`);

if (includeDebPackage)
  LINUX_TARGETS.push('deb');

async function afterSign(context: AfterPackContext): Promise<void> {
  config();
  const { appOutDir, electronPlatformName, packager } = context;
  if (electronPlatformName !== 'darwin') {
    consola.info('Notarization is only supported on macOS');
    return;
  }

  if (!process.env.APPLEID || !process.env.APPLEIDPASS || !process.env.IDENTITY) {
    consola.warn('APPLEID, or APPLEIDPASS or IDENTITY is not set, notarization will be skipped');
    return;
  }

  const appName = packager.appInfo.productFilename;
  const appPath = `${appOutDir}/${appName}.app`;

  consola.info(`\nPreparing to notarize the application: ${appPath}\n`);

  try {
    await notarize({
      appPath,
      appleId: process.env.APPLEID,
      appleIdPassword: process.env.APPLEIDPASS,
      teamId: process.env.IDENTITY,
    });
    consola.info(`\nNotarization of ${appPath} was complete\n`);
  }
  catch (error) {
    consola.error(error);
    process.exit(1);
  }
}

/**
 * The electron-builder configuration, typed by the `Configuration` export of the package itself.
 *
 * @see https://www.electron.build/configuration#configuration
 */
export default {
  appId: 'com.rotki.app',
  compression: 'normal',
  directories: {
    output: 'build',
    buildResources: 'buildResources',
  },
  files: [
    'dist/**',
    '!node_modules/**',
  ],
  publish: {
    provider: 'github',
    vPrefixedTagName: true,
    releaseType: 'draft',
  },
  buildVersion: process.env.ROTKI_VERSION,
  // eslint-disable-next-line no-template-curly-in-string -- electron-builder interpolates these placeholders itself; a JS template literal would resolve them here instead
  artifactName: '${productName}-${platform}_${arch}-v${buildVersion}.${ext}',
  extraResources: [{
    from: '../../build/backend',
    to: 'backend',
    filter: ['**/*'],
  }, {
    from: '../../build/colibri/bin',
    to: 'colibri',
    filter: ['**/*'],
  }, {
    from: '../../build/starling/bin',
    to: 'starling',
    filter: ['**/*'],
  }],
  dmg: {
    sign: false,
  },
  nsis: {
    license: '../../LICENSE.md',
    createDesktopShortcut: false,
  },
  electronLanguages: ['en-US', 'de', 'es', 'fr', 'el', 'ru', 'tr', 'zh-CN'],
  mac: {
    target: [{
      target: isDevBuild ? 'dmg' : 'default',
    }],
    category: 'public.app-category.finance',
    icon: 'public/assets/images/rotki.icns',
    minimumSystemVersion: '13.0',
    ...(isCI || process.env.CERTIFICATE_OSX_APPLICATION
      ? {
          identity: 'Rotki Solutions GmbH (6H86XUVS7L)',
          hardenedRuntime: true,
          gatekeeperAssess: false,
          entitlements: 'signing/entitlements.mac.plist',
          entitlementsInherit: 'signing/entitlements.mac.plist',
        }
      : {
          identity: null,
        }),
  },
  win: {
    target: ['nsis'],
    icon: 'public/assets/images/rotki.ico',
  },
  linux: {
    target: LINUX_TARGETS,
    icon: 'public/assets/images/rotki_1024x1024.png',
    category: 'Finance',
  },
  ...(isCI ? { afterSign } : {}),
} satisfies Configuration;
