export interface ReleaseSponsor {
  /** Path below `public/`, square, for example `/assets/images/sponsorship/1.44.0_ambire.png`. */
  image: string;
  name: string;
}

/**
 * The sponsor bundled with this release. Set it to `undefined` for a release without one, and the
 * login screen and the drawer advertise the free slot instead.
 */
export const RELEASE_SPONSOR: ReleaseSponsor | undefined = undefined;
