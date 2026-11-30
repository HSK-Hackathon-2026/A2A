// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

import {Attestation, ReviewResolver} from "../src/ReviewResolver.sol";

struct AttestationRequestData {
    address recipient;
    uint64 expirationTime;
    bool revocable;
    bytes32 refUID;
    bytes data;
    uint256 value;
}

struct AttestationRequest {
    bytes32 schema;
    AttestationRequestData data;
}

struct RevocationRequestData {
    bytes32 uid;
    uint256 value;
}

struct RevocationRequest {
    bytes32 schema;
    RevocationRequestData data;
}

interface ISchemaRegistry {
    function register(string calldata schema, address resolver, bool revocable) external returns (bytes32);
}

interface IEAS {
    function attest(AttestationRequest calldata request) external payable returns (bytes32);
    function revoke(RevocationRequest calldata request) external payable;
    function getAttestation(bytes32 uid) external view returns (Attestation memory);
}

/// @dev The one forge cheatcode used here: report a test as skipped instead of passing it without running it.
interface Vm {
    function skip(bool) external;
}

/// @dev Someone who is not a registered attester, going through the real EAS.
contract Outsider {
    function attest(IEAS eas, AttestationRequest calldata req) external returns (bytes32) {
        return eas.attest(req);
    }
}

/// Against the EAS that is actually deployed on HashKey Chain. Run with a fork:
///   forge test --match-contract Fork --fork-url https://testnet.hsk.xyz
/// Without a fork there is no EAS at the predeploy address and every test is reported as skipped.
contract ReviewResolverForkTest {
    ISchemaRegistry constant REGISTRY = ISchemaRegistry(0x4200000000000000000000000000000000000020);
    IEAS constant EAS = IEAS(0x4200000000000000000000000000000000000021);
    Vm constant VM = Vm(address(uint160(uint256(keccak256("hevm cheat code")))));
    address constant SELLER = address(0x5E11E4);
    address constant PAYER = address(0xB0B);

    bool forked;
    ReviewResolver res;
    bytes32 schema;

    function setUp() public {
        forked = address(EAS).code.length > 0;
        if (!forked) return;
        res = new ReviewResolver(address(EAS), address(this), address(this)); // this test is owner and attester
        schema = REGISTRY.register(res.SCHEMA(), address(res), true);
    }

    function _request(bytes32 ref, address seller, address payer, uint8 score)
        internal
        view
        returns (AttestationRequest memory)
    {
        bytes memory data =
            abi.encode(ref, keccak256("settlement tx"), uint64(11155111), seller, payer, uint64(1_000_201), score, keccak256("good work"));
        return AttestationRequest(schema, AttestationRequestData(seller, 0, true, bytes32(0), data, 0));
    }

    function testForkSchemaUidIsWhatWeComputeOffChain() public {
        if (!forked) return VM.skip(true);
        require(schema == keccak256(abi.encodePacked(res.SCHEMA(), address(res), true)), "schema uid formula");
        require(schema == res.schemaUid(), "the resolver expects the uid the registry assigned");
    }

    function testForkOtherSchemaOnThisResolverIsRejected() public {
        if (!forked) return VM.skip(true);
        bytes32 other = REGISTRY.register(res.SCHEMA(), address(res), false); // same fields, not revocable
        bytes memory data =
            abi.encode(keccak256("flow-fork-7"), keccak256("tx"), uint64(11155111), SELLER, PAYER, uint64(1), uint8(5), keccak256("x"));
        AttestationRequest memory req = AttestationRequest(other, AttestationRequestData(SELLER, 0, false, bytes32(0), data, 0));
        try EAS.attest(req) returns (bytes32) {
            revert("a review under another schema was counted");
        } catch {}
        AttestationRequest memory expiring = _request(keccak256("flow-fork-8"), SELLER, PAYER, 5);
        expiring.data.expirationTime = uint64(block.timestamp + 1 days);
        try EAS.attest(expiring) returns (bytes32) {
            revert("an expiring review was counted");
        } catch {}
        require(res.reviewCount(SELLER) == 0, "nothing counted");
    }

    function testForkRealEasWritesAReviewThroughTheResolver() public {
        if (!forked) return VM.skip(true);
        bytes32 ref = keccak256("flow-fork-1");
        bytes32 uid = EAS.attest(_request(ref, SELLER, PAYER, 5));
        require(res.reviewOf(ref) == uid, "the resolver saw the uid EAS assigned");
        require(res.reviewCount(SELLER) == 1 && res.averageTimes100(SELLER) == 500, "counts");
        Attestation memory a = EAS.getAttestation(uid);
        require(a.attester == address(this) && a.recipient == SELLER && a.schema == schema, "stored in EAS");
    }

    function testForkRealEasRejectsWhatTheResolverRejects() public {
        if (!forked) return VM.skip(true);
        bytes32 ref = keccak256("flow-fork-2");
        EAS.attest(_request(ref, SELLER, PAYER, 4));
        try EAS.attest(_request(ref, SELLER, PAYER, 5)) returns (bytes32) {
            revert("second review of one payment");
        } catch {}
        try EAS.attest(_request(keccak256("flow-fork-3"), SELLER, PAYER, 6)) returns (bytes32) {
            revert("score 6");
        } catch {}
        try EAS.attest(_request(keccak256("flow-fork-4"), SELLER, SELLER, 5)) returns (bytes32) {
            revert("self review");
        } catch {}
        Outsider outsider = new Outsider();
        try outsider.attest(EAS, _request(keccak256("flow-fork-5"), SELLER, PAYER, 5)) returns (bytes32) {
            revert("an unregistered attester wrote a review");
        } catch {}
        require(res.reviewCount(SELLER) == 1 && res.scoreSum(SELLER) == 4, "only the first review stands");
    }

    function testForkRevokeThroughRealEas() public {
        if (!forked) return VM.skip(true);
        bytes32 ref = keccak256("flow-fork-6");
        bytes32 uid = EAS.attest(_request(ref, SELLER, PAYER, 2));
        EAS.revoke(RevocationRequest(schema, RevocationRequestData(uid, 0)));
        require(res.reviewCount(SELLER) == 0 && res.reviewOf(ref) == res.REVOKED(), "revoked");
        try EAS.attest(_request(ref, SELLER, PAYER, 5)) returns (bytes32) {
            revert("payment reviewed again after a revoke");
        } catch {}
    }
}
