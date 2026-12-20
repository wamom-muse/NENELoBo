package main

import (
	"encoding/json"
	"fmt"
	"log"
	"net/http"
	"os"
	"path/filepath"
	"sort"
	"time"
)

// Bumpガチャのプロセカ連動用に、マスターデータ（cards.json 約36MB /
// gachas.json 約52MB）から必要な項目だけ切り出した軽量カタログを
// /app/assets/gacha-catalog.json に生成する。bot はこのカタログだけを読む。
// 実マスターデータのフィールド欠落で落ちないよう、知らない項目は無視し、
// 必須項目が欠けた要素は読み飛ばす防御的なパースにする。

// テストで差し替えるため var。
var catalogBaseURL = "https://raw.githubusercontent.com/Sekai-World/sekai-master-db-diff/refs/heads/main/"

// --- マスターデータ側の受け口（必要な項目だけ） ---

type masterCard struct {
	ID             int     `json:"id"`
	CardRarityType string  `json:"cardRarityType"`
	Prefix         string  `json:"prefix"`
	CharacterID    int     `json:"characterId"`
	CardSupplyID   int     `json:"cardSupplyId"`
	ReleaseAt      float64 `json:"releaseAt"`
}

type masterCharacter struct {
	ID        int    `json:"id"`
	FirstName string `json:"firstName"`
	GivenName string `json:"givenName"`
}

type masterCardSupply struct {
	ID             int    `json:"id"`
	CardSupplyType string `json:"cardSupplyType"`
}

type masterGachaRate struct {
	CardRarityType string  `json:"cardRarityType"`
	Rate           float64 `json:"rate"`
}

type masterGachaPickup struct {
	CardID int `json:"cardId"`
}

type masterGachaDetail struct {
	CardID int     `json:"cardId"`
	Weight float64 `json:"weight"`
}

type masterGachaBehavior struct {
	GachaBehaviorType    string  `json:"gachaBehaviorType"`
	CostResourceType     string  `json:"costResourceType"`
	CostResourceQuantity float64 `json:"costResourceQuantity"`
}

type masterGacha struct {
	ID                    int                   `json:"id"`
	Name                  string                `json:"name"`
	GachaType             string                `json:"gachaType"`
	StartAt               float64               `json:"startAt"`
	EndAt                 float64               `json:"endAt"`
	GachaCardRarityRates  []masterGachaRate     `json:"gachaCardRarityRates"`
	GachaPickups          []masterGachaPickup   `json:"gachaPickups"`
	GachaDetails          []masterGachaDetail   `json:"gachaDetails"`
	GachaBehaviors        []masterGachaBehavior `json:"gachaBehaviors"`
}

// --- カタログ側（bot が読む形） ---

type catalogCard struct {
	ID          int    `json:"id"`
	Rarity      string `json:"rarity"`
	Prefix      string `json:"prefix"`
	CharacterID int    `json:"characterId"`
	SupplyType  string `json:"supplyType"`
	ReleaseAt   int64  `json:"releaseAt,omitempty"`
}

type catalogDetail struct {
	CardID int     `json:"cardId"`
	Weight float64 `json:"weight"`
}

type catalogBehavior struct {
	Type                 string  `json:"type"`
	CostResourceType     string  `json:"costResourceType"`
	CostResourceQuantity float64 `json:"costResourceQuantity"`
}

type catalogGacha struct {
	ID            int               `json:"id"`
	Name          string            `json:"name"`
	GachaType     string            `json:"gachaType,omitempty"`
	StartAt       int64             `json:"startAt"`
	EndAt         int64             `json:"endAt"`
	Rates         map[string]float64 `json:"rates"`
	PickupCardIDs []int             `json:"pickupCardIds"`
	Details       []catalogDetail   `json:"details"`
	Behaviors     []catalogBehavior `json:"behaviors"`
}

type gachaCatalog struct {
	Version            int               `json:"version"`
	GeneratedAt        int64             `json:"generatedAt"`
	Cards              []catalogCard     `json:"cards"`
	Characters         map[string]string `json:"characters"`
	Gachas             []catalogGacha    `json:"gachas"`
	EverInGachaCardIDs []int             `json:"everInGachaCardIds"`
}

// buildCatalog はマスターデータの切り出し。ガチャは「直近に終了したもの
// から、3週間以内に始まるもの」だけ残す（bot が要るのは開催中判定と
// 終了直後の精算だけ）。排出実績のあるカードID集合は全ガチャから集める
// （収集率の分母用）。
func buildCatalog(
	cards []masterCard,
	characters []masterCharacter,
	supplies []masterCardSupply,
	gachas []masterGacha,
	now time.Time,
) gachaCatalog {
	supplyTypeByID := make(map[int]string, len(supplies))
	for _, supply := range supplies {
		if supply.CardSupplyType != "" {
			supplyTypeByID[supply.ID] = supply.CardSupplyType
		}
	}

	catalog := gachaCatalog{
		Version:     1,
		GeneratedAt: now.UnixMilli(),
		Characters:  make(map[string]string),
	}
	for _, character := range characters {
		name := character.FirstName + character.GivenName
		if name == "" {
			name = character.GivenName
		}
		if name != "" {
			catalog.Characters[fmt.Sprintf("%d", character.ID)] = name
		}
	}
	for _, card := range cards {
		if card.ID == 0 || card.CardRarityType == "" {
			continue
		}
		supplyType, ok := supplyTypeByID[card.CardSupplyID]
		if !ok || supplyType == "" {
			supplyType = "normal"
		}
		catalog.Cards = append(catalog.Cards, catalogCard{
			ID:          card.ID,
			Rarity:      card.CardRarityType,
			Prefix:      card.Prefix,
			CharacterID: card.CharacterID,
			SupplyType:  supplyType,
			ReleaseAt:   int64(card.ReleaseAt),
		})
	}

	ever := make(map[int]bool)
	nowMs := now.UnixMilli()
	windowStart := nowMs - int64(48*time.Hour/time.Millisecond)
	windowEnd := nowMs + int64(21*24*time.Hour/time.Millisecond)
	for _, gacha := range gachas {
		for _, detail := range gacha.GachaDetails {
			if detail.CardID != 0 {
				ever[detail.CardID] = true
			}
		}
		startAt := int64(gacha.StartAt)
		endAt := int64(gacha.EndAt)
		if gacha.ID == 0 || endAt < windowStart || startAt > windowEnd {
			continue
		}
		entry := catalogGacha{
			ID:        gacha.ID,
			Name:      gacha.Name,
			GachaType: gacha.GachaType,
			StartAt:   startAt,
			EndAt:     endAt,
			Rates:     make(map[string]float64),
		}
		for _, rate := range gacha.GachaCardRarityRates {
			if rate.CardRarityType != "" && rate.Rate > 0 {
				entry.Rates[rate.CardRarityType] = rate.Rate
			}
		}
		for _, pickup := range gacha.GachaPickups {
			if pickup.CardID != 0 {
				entry.PickupCardIDs = append(entry.PickupCardIDs, pickup.CardID)
			}
		}
		for _, detail := range gacha.GachaDetails {
			if detail.CardID != 0 && detail.Weight > 0 {
				entry.Details = append(entry.Details, catalogDetail{
					CardID: detail.CardID,
					Weight: detail.Weight,
				})
			}
		}
		for _, behavior := range gacha.GachaBehaviors {
			entry.Behaviors = append(entry.Behaviors, catalogBehavior{
				Type:                 behavior.GachaBehaviorType,
				CostResourceType:     behavior.CostResourceType,
				CostResourceQuantity: behavior.CostResourceQuantity,
			})
		}
		catalog.Gachas = append(catalog.Gachas, entry)
	}
	for cardID := range ever {
		catalog.EverInGachaCardIDs = append(catalog.EverInGachaCardIDs, cardID)
	}
	sort.Ints(catalog.EverInGachaCardIDs)
	return catalog
}

// catalogUpdater は ETag 付きでマスターデータを取得し、カタログを更新する。
// 変わっていないファイルは本文を再ダウンロードしない（cards/gachas は
// 合わせて約88MBあるため）。取得に失敗した項目は前回の切り出しを使い、
// カタログ自体は古いまま残す（bot 側が鮮度を見てフォールバックする）。
type catalogUpdater struct {
	client     *http.Client
	etags      map[string]string
	cards      []masterCard
	characters []masterCharacter
	supplies   []masterCardSupply
	gachas     []masterGacha
	loaded     map[string]bool
}

func newCatalogUpdater() *catalogUpdater {
	return &catalogUpdater{
		client: &http.Client{Timeout: 120 * time.Second},
		etags:  make(map[string]string),
		loaded: make(map[string]bool),
	}
}

// fetchConditional は ETag が一致すれば本文を読まずに notModified を返す。
func (u *catalogUpdater) fetchConditional(url string, target interface{}) (notModified bool, err error) {
	req, err := http.NewRequest(http.MethodGet, url, nil)
	if err != nil {
		return false, err
	}
	if etag := u.etags[url]; etag != "" {
		req.Header.Set("If-None-Match", etag)
	}
	resp, err := u.client.Do(req)
	if err != nil {
		return false, err
	}
	defer resp.Body.Close()
	if resp.StatusCode == http.StatusNotModified {
		return true, nil
	}
	if resp.StatusCode != http.StatusOK {
		return false, fmt.Errorf("ダウンロード失敗: ステータスコード %d", resp.StatusCode)
	}
	if err := json.NewDecoder(resp.Body).Decode(target); err != nil {
		return false, fmt.Errorf("JSON解析失敗: %w", err)
	}
	if etag := resp.Header.Get("ETag"); etag != "" {
		u.etags[url] = etag
	}
	return false, nil
}

// update はカタログを再生成して dir/gacha-catalog.json へ原子的に書く。
// 本文の再ダウンロードは ETag で避けるが、ファイル自体は毎回書き直して
// generatedAt を進める。downloader が止まれば generatedAt が古くなり、
// bot 側の鮮度判定でフォールバックできる。
func (u *catalogUpdater) update(dir string, now time.Time) error {
	targets := []struct {
		file   string
		target interface{}
	}{
		{"cards.json", &u.cards},
		{"gachas.json", &u.gachas},
		{"gameCharacters.json", &u.characters},
		{"cardSupplies.json", &u.supplies},
	}
	for _, entry := range targets {
		notModified, err := u.fetchConditional(catalogBaseURL+entry.file, entry.target)
		if err != nil {
			if !u.loaded[entry.file] {
				return fmt.Errorf("%s: %w", entry.file, err)
			}
			log.Printf("ガチャカタログ: %s の取得に失敗、前回の内容を使います: %v", entry.file, err)
			continue
		}
		u.loaded[entry.file] = true
		_ = notModified
	}

	dest := filepath.Join(dir, "gacha-catalog.json")

	catalog := buildCatalog(u.cards, u.characters, u.supplies, u.gachas, now)
	data, err := json.Marshal(catalog)
	if err != nil {
		return err
	}
	tmp := dest + ".tmp"
	if err := os.WriteFile(tmp, data, 0o644); err != nil {
		return err
	}
	if err := os.Rename(tmp, dest); err != nil {
		os.Remove(tmp)
		return err
	}
	log.Printf("ガチャカタログ更新: カード %d 件 / ガチャ %d 件 / %d bytes",
		len(catalog.Cards), len(catalog.Gachas), len(data))
	return nil
}
