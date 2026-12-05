// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

import {Base} from "./Base.sol";
import {JurorRegistry} from "../src/JurorRegistry.sol";
import {EventOracle} from "../src/EventOracle.sol";

contract JurorRegistryTest is Base {
    function setUp() public {
        deploy();
    }

    function testRegistrarRegistersDeIdentifiedJuror() public {
        address wallet = jurorWallet(0);
        vm.prank(REGISTRAR);
        registry.register(wallet, identity(0));
        require(registry.isJuror(wallet), "not juror");
        require(registry.identityOf(wallet) == identity(0), "commitment");
        require(registry.identityUsed(identity(0)), "identity used");
        require(registry.jurorCount() == 1 && registry.jurorAt(0) == wallet, "list");
        require(!registry.isJuror(TRADER1), "stranger");
    }

    function testOnlyRegistrarCanRegister() public {
        vm.expectRevert(bytes("Only registrar"));
        vm.prank(TRADER1);
        registry.register(TRADER1, identity(0));
        vm.expectRevert(bytes("Only registrar"));
        registry.register(jurorWallet(0), identity(0));
    }

    function testRejectsZeroWalletOrCommitment() public {
        vm.expectRevert(bytes("Invalid juror"));
        vm.prank(REGISTRAR);
        registry.register(address(0), identity(0));
        vm.expectRevert(bytes("Invalid juror"));
        vm.prank(REGISTRAR);
        registry.register(jurorWallet(0), bytes32(0));
    }

    /// One person, one wallet: the same identity cannot register a second wallet.
    function testIdentityIsUnique() public {
        registerJurors(1);
        vm.expectRevert(bytes("Identity already registered"));
        vm.prank(REGISTRAR);
        registry.register(jurorWallet(1), identity(0));
        require(registry.jurorCount() == 1, "count");
    }

    function testWalletCannotRegisterTwice() public {
        registerJurors(1);
        vm.expectRevert(bytes("Already juror"));
        vm.prank(REGISTRAR);
        registry.register(jurorWallet(0), identity(1));
    }

    function testTraderCannotBecomeJuror() public {
        uint256 id = createCase();
        buy(TRADER1, id, EventOracle.Answer.Yes, 1 ether);
        require(market.hasTraded(TRADER1), "hasTraded");
        vm.expectRevert(bytes("Trader cannot be juror"));
        vm.prank(REGISTRAR);
        registry.register(TRADER1, identity(0));
    }

    function testJurorCannotTrade() public {
        registerJurors(1);
        uint256 id = createCase();
        address juror = jurorWallet(0);
        vm.deal(juror, 1 ether);
        vm.expectRevert(bytes("Jurors cannot trade"));
        vm.prank(juror);
        market.buy{value: 1 ether}(id, EventOracle.Answer.Yes);
        require(!market.hasTraded(juror), "juror traded");
    }

    function testMarketCanBeSetOnceByRegistrarOnly() public {
        vm.expectRevert(bytes("Market set"));
        vm.prank(REGISTRAR);
        registry.setMarket(address(1234));
        JurorRegistry fresh = new JurorRegistry(REGISTRAR, RESOLVER);
        vm.expectRevert(bytes("Only registrar"));
        fresh.setMarket(address(market));
        vm.expectRevert(bytes("Invalid market"));
        vm.prank(REGISTRAR);
        fresh.setMarket(address(0));
        vm.prank(REGISTRAR);
        fresh.setMarket(address(market));
        require(fresh.market() == address(market), "market");
    }

    function testConstructorRejectsZeroRoles() public {
        vm.expectRevert(bytes("Invalid registrar"));
        new JurorRegistry(address(0), RESOLVER);
        vm.expectRevert(bytes("Invalid resolver"));
        new JurorRegistry(REGISTRAR, address(0));
        require(registry.resolver() == RESOLVER, "resolver");
    }

    /// Registration waits for the market link, so the trader check is active from the first juror.
    function testRejectsRegistrationBeforeMarketIsSet() public {
        JurorRegistry fresh = new JurorRegistry(REGISTRAR, RESOLVER);
        vm.expectRevert(bytes("Market not set"));
        vm.prank(REGISTRAR);
        fresh.register(jurorWallet(0), identity(0));
        require(fresh.jurorCount() == 0, "count");
        vm.prank(REGISTRAR);
        fresh.setMarket(address(market));
        vm.prank(REGISTRAR);
        fresh.register(jurorWallet(0), identity(0));
        require(fresh.isJuror(jurorWallet(0)), "registered after link");
    }

    function testRegistrarAndResolverCannotBeJurors() public {
        vm.expectRevert(bytes("Role cannot be juror"));
        vm.prank(REGISTRAR);
        registry.register(REGISTRAR, identity(0));
        vm.expectRevert(bytes("Role cannot be juror"));
        vm.prank(REGISTRAR);
        registry.register(RESOLVER, identity(1));
        require(registry.jurorCount() == 0 && !registry.identityUsed(identity(0)), "nothing registered");
    }
}
