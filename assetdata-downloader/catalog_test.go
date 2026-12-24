package main

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"testing"
	"time"
)

func TestBuildCatalog(t *testing.T) {
	now := time.Date(2027, 1, 1, 12, 0, 0, 0, time.UTC)
	nowMs := float64(now.UnixMilli())
	cards := []masterCard{
		{ID: 1, CardRarityType: "rarity_4", Prefix: "新規", CharacterID: 10, CardSupplyID: 3, ReleaseAt: nowMs - 1000},
		{ID: 2, CardRarityType: "rarity_2", Prefix: "通常", CharacterID: 10, CardSupplyID: 1, ReleaseAt: nowMs - 1000},
		{ID: 0, CardRarityType: "rarity_4"}, // ID欠落は読み飛ばす
		{ID: 3},                              // レアリティ欠落は読み飛ばす
	}
	characters := []masterCharacter{{ID: 10, FirstName: "星乃", GivenName: "一歌"}}
	supplies := []masterCardSupply{
		{ID: 1, CardSupplyType: "normal"},
		{ID: 3, CardSupplyType: "term_limited"},
	}
	gachas := []masterGacha{
		{
			ID: 100, Name: "開催中ガチャ", StartAt: nowMs - 1000, EndAt: nowMs + 1000,
			GachaCardRarityRates: []masterGachaRate{
				{CardRarityType: "rarity_4", Rate: 3},
				{CardRarityType: "rarity_2", Rate: 88.5},
			},
			GachaPickups:   []masterGachaPickup{{CardID: 1}},
			GachaDetails:   []masterGachaDetail{{CardID: 1, Weight: 400000}, {CardID: 2, Weight: 100}},
			GachaBehaviors: []masterGachaBehavior{{GachaBehaviorType: "normal", CostResourceType: "jewel", CostResourceQuantity: 3000}},
		},
		{
			// 昔のガチャはカタログに残さないが、排出実績には数える
			ID: 50, Name: "昔のガチャ", StartAt: nowMs - 1e11, EndAt: nowMs - 1e11,
			GachaDetails: []masterGachaDetail{{CardID: 99, Weight: 1}},
		},
	}

	catalog := buildCatalog(cards, characters, supplies, gachas, now)

	if len(catalog.Cards) != 2 {
		t.Fatalf("cards = %d, want 2", len(catalog.Cards))
	}
	if catalog.Cards[0].SupplyType != "term_limited" {
		t.Errorf("supplyType = %q, want term_limited", catalog.Cards[0].SupplyType)
	}
	if catalog.Characters["10"] != "星乃一歌" {
		t.Errorf("character name = %q", catalog.Characters["10"])
	}
	if len(catalog.Gachas) != 1 || catalog.Gachas[0].ID != 100 {
		t.Fatalf("gachas = %+v, want only id 100", catalog.Gachas)
	}
	if catalog.Gachas[0].Rates["rarity_4"] != 3 {
		t.Errorf("rate = %v", catalog.Gachas[0].Rates)
	}
	ever := make(map[int]bool)
	for _, id := range catalog.EverInGachaCardIDs {
		ever[id] = true
	}
	if !ever[1] || !ever[2] || !ever[99] {
		t.Errorf("everInGachaCardIds = %v, want 1,2,99", catalog.EverInGachaCardIDs)
	}
}

func TestFetchConditionalUsesETag(t *testing.T) {
	var sawIfNoneMatch string
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		sawIfNoneMatch = r.Header.Get("If-None-Match")
		if sawIfNoneMatch == `"v1"` {
			w.WriteHeader(http.StatusNotModified)
			return
		}
		w.Header().Set("ETag", `"v1"`)
		_ = json.NewEncoder(w).Encode([]masterCard{{ID: 1, CardRarityType: "rarity_4"}})
	}))
	defer server.Close()

	updater := newCatalogUpdater()
	var cards []masterCard
	notModified, err := updater.fetchConditional(server.URL, &cards)
	if err != nil || notModified || len(cards) != 1 {
		t.Fatalf("first fetch: notModified=%v err=%v cards=%v", notModified, err, cards)
	}
	notModified, err = updater.fetchConditional(server.URL, &cards)
	if err != nil || !notModified {
		t.Fatalf("second fetch: notModified=%v err=%v", notModified, err)
	}
	if sawIfNoneMatch != `"v1"` {
		t.Errorf("If-None-Match = %q", sawIfNoneMatch)
	}
}

func TestCatalogUpdateWritesFile(t *testing.T) {
	now := time.Date(2027, 1, 1, 12, 0, 0, 0, time.UTC)
	nowMs := float64(now.UnixMilli())
	bodies := map[string]interface{}{
		"/cards.json":          []masterCard{{ID: 1, CardRarityType: "rarity_4", Prefix: "新規", CharacterID: 10, CardSupplyID: 1, ReleaseAt: nowMs - 1000}},
		"/gachas.json":         []masterGacha{{ID: 100, Name: "開催中", StartAt: nowMs - 1000, EndAt: nowMs + 1000, GachaPickups: []masterGachaPickup{{CardID: 1}}, GachaDetails: []masterGachaDetail{{CardID: 1, Weight: 1}}}},
		"/gameCharacters.json": []masterCharacter{{ID: 10, FirstName: "星乃", GivenName: "一歌"}},
		"/cardSupplies.json":   []masterCardSupply{{ID: 1, CardSupplyType: "normal"}},
	}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, ok := bodies[r.URL.Path]
		if !ok {
			http.NotFound(w, r)
			return
		}
		_ = json.NewEncoder(w).Encode(body)
	}))
	defer server.Close()

	originalBaseURL := catalogBaseURL
	catalogBaseURL = server.URL + "/"
	defer func() { catalogBaseURL = originalBaseURL }()

	updater := newCatalogUpdater()
	dir := t.TempDir()
	if err := updater.update(dir, now); err != nil {
		t.Fatal(err)
	}
	dest := filepath.Join(dir, "gacha-catalog.json")
	var roundTrip gachaCatalog
	raw, err := os.ReadFile(dest)
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(raw, &roundTrip); err != nil {
		t.Fatal(err)
	}
	if len(roundTrip.Gachas) != 1 || roundTrip.Gachas[0].PickupCardIDs[0] != 1 {
		t.Errorf("roundTrip gachas = %+v", roundTrip.Gachas)
	}
}
