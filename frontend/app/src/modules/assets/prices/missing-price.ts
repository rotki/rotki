export interface MissingPrice {
  fromAsset: string;
  time: number;
  toAsset: string;
}

export interface EditableMissingPrice extends MissingPrice {
  price: string;
  saved: boolean;
  useRefreshedHistoricalPrice: boolean;
}
