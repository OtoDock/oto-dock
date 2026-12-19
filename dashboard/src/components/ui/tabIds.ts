// A tab list's ids: a tab names its panel, and the panel names its tab, from
// one prefix the page gives `ScrollableTabs` (components/ScrollableTabs.tsx).

/** The tab's id. */
export const tabId = (idBase: string, id: string) => `${idBase}-tab-${id}`
/** The panel's id, which the page renders for the chosen tab. */
export const tabPanelId = (idBase: string, id: string) => `${idBase}-panel-${id}`
